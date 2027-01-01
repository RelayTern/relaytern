"""T-032 看板非正常退出后重启时发 GitHub 提醒。gh 一律是 tests/fake_gh.py（autouse 的 fake_gh 来自 test_notify.py），绝不调用真实的 gh。

「非正常退出」的模拟：只释放项目文件锁（进程被结束时系统也只做这件事），不调用 close()；再建一个 Auto 和 Notifier 就是重启的看板
（与 routes.mount 的顺序相同），最后模拟 web.main 的一次开启。"""

from __future__ import annotations

import pytest

from nexus.auto import notify, restart
from nexus.auto.scheduler import Auto

from .test_auto import ROOT, fake_clis, make, project  # noqa: F401
from .test_notify import REPO, body, fake_gh, finish, gh_calls, notifier, notify_toml, opened, requests, to_approve  # noqa: F401

TITLE = "自动流转没能开启"


@pytest.fixture
def start(project, dbp, nexus_data):
    """构造和开启之间先检查一次，模拟通知线程抢先醒来。"""
    made: list[Auto] = []

    def _start() -> tuple[Auto, notify.Notifier]:
        auto = Auto(project, dbp, nexus_data, interval=None)
        made.append(auto)
        n = notify.Notifier(auto)
        assert not auto.enabled
        n.sync()
        n.startup()
        return auto, n

    yield _start
    for auto in made:
        auto.close()


def crash(auto: Auto) -> None:
    """进程被结束：系统释放文件锁，close() 没有运行。"""
    auto.lockfile.close()
    auto.lockfile = None


def failed_restart(auto):
    (auto.dir / "state.json").write_text("{", encoding="utf-8")
    crash(auto)


def test_crash_with_switch_on_and_failed_start_sends_one_fixed_issue(make, start, project, fake_gh):
    notify_toml(project)
    failed_restart(make())
    auto, n = start()
    assert not auto.enabled and "计数文件" in auto.halt
    n.sync()
    n.sync()
    assert requests(fake_gh) == [("GET", f"repos/{REPO}"), ("POST", f"repos/{REPO}/issues")]  # 发之前确认私有
    [issue] = opened(fake_gh)
    assert set(issue) == {"title", "body"} and issue["title"] == f"[{project.name}] {TITLE}"
    assert body(issue) == [f"- 项目：{project.name}", f"- 事件：{TITLE}", f"- 原因：{restart.REASON}"]
    assert n.status()["loaded"] is False and n.status()["problem"] == ""


@pytest.mark.parametrize("how", ["close", "off", "stop", "halt", "crash"])
def test_normal_exit_or_switch_off_sends_nothing(make, start, project, fake_gh, how):
    """正常和异常重启后自动开启，没有中断任务就不提醒。"""
    notify_toml(project)
    auto = make()
    assert (auto.dir / restart.MARKER).is_file()
    if how == "close":
        auto.close()
    else:
        if how == "off":
            auto.enable(False)
        elif how == "stop":
            auto.stop()
        elif how == "halt":  # 计数文件坏了，调度器整体停下
            (auto.dir / "state.json").write_text("{", encoding="utf-8")
            assert auto.tick() is None and not auto.enabled and "计数文件" in auto.halt
            (auto.dir / "state.json").unlink()
        crash(auto)
    assert (auto.dir / restart.MARKER).exists() == (how == "crash")
    auto, n = start()
    assert auto.enabled
    n.sync()
    assert gh_calls(fake_gh) == [] and n.boot is None


def test_repeated_restarts_send_once_and_switch_on_closes_it(make, start, project, fake_gh):
    notify_toml(project)
    failed_restart(make())
    auto, n = start()
    n.sync()
    crash(auto)  # 人一直没打开开关：非正常退出、正常退出都不再开新的
    auto, n = start()
    n.sync()
    auto.close()
    auto, n = start()
    n.sync()
    assert len(opened(fake_gh)) == 1 and not auto.enabled
    (auto.dir / "state.json").unlink()
    auto.enable(True)  # 人打开开关（经过 Notifier）：解除，关闭这条 issue
    n.sync()
    n.sync()
    assert requests(fake_gh)[-1] == ("PATCH", f"repos/{REPO}/issues/1") and len(gh_calls(fake_gh)) == 3
    auto.close()  # 之后正常退出、重启：不再发
    _, n = start()
    n.sync()
    assert len(gh_calls(fake_gh)) == 3


def test_boot_config_is_only_for_the_restart_notice(make, start, project, dbp, fake_gh):
    """启动时读入的配置只用于这条提醒：开关打开之前，别的事件不开，已开的 issue（这里是解除了的「等你确认」）也不关。"""
    notify_toml(project)
    first = make()
    tid = to_approve(dbp, project)
    notifier(first).sync()
    failed_restart(first)
    finish(dbp, project, tid)
    to_approve(dbp, project)  # T-002 等你确认：开关打开之前不发
    _, n = start()
    n.sync()
    assert [i["title"] for i in opened(fake_gh)] == [f"[{project.name}] T-001 等你确认", f"[{project.name}] {TITLE}"]
    assert "PATCH" not in [m for m, _ in requests(fake_gh)]


@pytest.mark.parametrize("text", [None, '[github]\nrepo = "owner"\n', "[github\n", "uncommitted"])
def test_missing_or_bad_config_sends_nothing(make, start, project, fake_gh, text):
    if text == "uncommitted":
        notify_toml(project, commit=False)
    elif text:
        notify_toml(project, text)
    failed_restart(make())
    auto, n = start()
    n.sync()  # 不抛出
    assert gh_calls(fake_gh) == [] and n.status()["repo"] is None
    assert (".nexus/notify.toml" in n.status()["problem"]) is (text is not None)  # 有问题只在看板提示；没有配置不提示


def test_public_repo_is_refused(make, start, project, fake_gh, monkeypatch):
    notify_toml(project)
    failed_restart(make())
    monkeypatch.setenv("FAKE_GH_MODE", "public")
    _, n = start()
    n.sync()
    assert requests(fake_gh) == [("GET", f"repos/{REPO}")] and "不是私有仓库" in n.status()["problem"]


def test_instance_without_lock_sends_nothing_and_keeps_marker(make, start, project, dbp, nexus_data, fake_gh):
    notify_toml(project)
    owner = make()
    other = Auto(project, dbp, nexus_data, interval=None)  # 拿不到项目文件锁
    try:
        n = notify.Notifier(other)
        n.startup()
        assert not other.enabled and "独占锁" in other.halt
        n.sync()
        assert gh_calls(fake_gh) == [] and n.boot is None and not (other.dir / restart.PENDING).exists()
    finally:
        other.close()
    assert (owner.dir / restart.MARKER).is_file()  # 负责的实例的运行标记不受影响
    crash(owner)
    _, n = start()
    n.sync()
    assert gh_calls(fake_gh) == []


def test_code_budget():
    """行数预算见 CONFIRMED.md「默认开启」「自动测试」「界面调整」「审计高危修复」「任务分支准备」「任务独立目录 G4」「任务独立目录 G4 收尾」「同步目标分支 G5」「安全小修」「沙箱隔离」「收尾小修」「用 API 接入模型」「安装和首次使用向导」「英文界面」。"""
    lines = lambda name: len((ROOT / "nexus" / "auto" / name).read_text(encoding="utf-8").splitlines())  # noqa: E731
    for name, limit in {"restart.py": 220, "notify.py": 268, "scheduler.py": 805}.items():
        assert lines(name) <= limit, name
