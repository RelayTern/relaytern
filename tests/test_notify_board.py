"""T-024 GitHub 提醒：去重记录、gh 失败、多实例、令牌、看板。辅助函数和 autouse 的 fake_gh（假 gh、去掉真实令牌）都来自 test_notify.py。"""

from __future__ import annotations

import subprocess

import pytest

from nexus import db as nx
from nexus.auto import notify, scheduler
from nexus.auto.scheduler import Auto
from nexus.chat import agents

from .test_auto import PAGE, app_client, calls, fake_clis, make, project, status, to_review  # noqa: F401
from .test_notify import GH_TOKENS, REPO, fake_gh, finish, gh_calls, notifier, notify_toml, opened, requests, to_approve  # noqa: F401

SECRETS = ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "AWS_SECRET_ACCESS_KEY", "XXX_SECRET")  # T-030：令牌、密钥类变量


# ---------- 去重记录、失败、多实例 ----------


def test_gh_failure_does_not_affect_auto_and_is_retried_once(make, project, dbp, fake_gh, monkeypatch):
    notify_toml(project)
    auto = make()
    to_review(dbp, project)
    monkeypatch.setenv("FAKE_GH_MODE", "fail")
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    n = notifier(auto)
    assert auto.tick() == "codex review T-001" and status(dbp, 1) == "approve"
    n.sync()  # 不抛出
    assert "退出码 1" in n.status()["problem"] and "simulated" in n.status()["problem"] and n.status()["repo"] == REPO
    assert auto.enabled and auto.halt == "" and auto.status()["tasks"]["T-001"]["paused"] == ""  # 自动流转不受影响
    n._events = lambda: 1 / 0  # 意外的错误也只记在看板上
    n.sync()
    assert "division by zero" in n.status()["problem"]
    del n._events  # gh 和 _events 都恢复正常：下次检查补开，只开一条
    monkeypatch.delenv("FAKE_GH_MODE")
    n.sync()
    n.sync()
    assert len(opened(fake_gh)) == 1 and n.status()["problem"] == ""


def test_deleted_issue_counts_as_closed(make, project, dbp, fake_gh, monkeypatch):
    notify_toml(project)
    auto = make()
    tid = to_approve(dbp, project)
    n = notifier(auto)
    n.sync()
    finish(dbp, project, tid)
    monkeypatch.setenv("FAKE_GH_MODE", "gone")
    n.sync()
    n.sync()
    assert requests(fake_gh)[2:] == [("PATCH", f"repos/{REPO}/issues/1")] and n.status()["problem"] == ""


def test_broken_record_sends_nothing(make, project, dbp, fake_gh):
    notify_toml(project)
    auto = make()
    tid = to_approve(dbp, project)
    (auto.dir / "notify.json").write_text(f'{{"repo": "{REPO}", "open": {{"approve:T-001": "1"}}}}', encoding="utf-8")
    n = notifier(auto)
    n.sync()
    finish(dbp, project, tid)
    n.sync()
    assert gh_calls(fake_gh) == [] and "notify.json" in n.status()["problem"]


def test_other_board_instance_sends_nothing(make, project, dbp, nexus_data, fake_gh):
    notify_toml(project)
    make()
    to_approve(dbp, project)
    other = Auto(project, dbp, nexus_data, interval=None)  # 拿不到项目文件锁：由负责的那个实例发
    try:
        n = notify.Notifier(other)
        with pytest.raises(nx.NexusError):  # 开关打不开：也不换上配置缓存
            other.enable(True)
        n.sync()
        assert gh_calls(fake_gh) == [] and n.status()["owner"] is False and n.status()["loaded"] is False
    finally:
        other.close()


# ---------- gh 只由看板进程调用：被调起的 CLI 不带 GitHub 令牌 ----------


def test_agent_cli_env_has_no_github_token(make, project, dbp, fake_gh, tmp_path, monkeypatch):
    for name in GH_TOKENS:
        monkeypatch.setenv(name, "secret-for-test")
    monkeypatch.setenv("UNRELATED_TOKEN_FOR_TEST", "dropped")  # T-030：白名单之外的变量也不带
    for name in SECRETS:
        monkeypatch.setenv(name, "secret-for-test")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))  # 白名单里的变量照常带上
    notify_toml(project)
    auto = make()
    to_review(dbp, project)
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    assert auto.tick() == "codex review T-001"
    record = calls(tmp_path)[-1]  # 自动流转调起的评审方
    assert record["chat"] is None and record["tokens"] == []
    assert not set(map(str.upper, record["env"])) & set(SECRETS) and "CODEX_HOME" in map(str.upper, record["env"])
    tree = agents.Tree(["claude"], project, subprocess.PIPE, True)  # 群聊调起的成员：同一个入口
    try:
        tree.proc.communicate(b"T-001", timeout=30)
    finally:
        tree.close()
    record = calls(tmp_path)[-1]
    assert record["chat"] == "1" and record["tokens"] == []
    assert not set(map(str.upper, record["env"])) & set(SECRETS) and "CODEX_HOME" in map(str.upper, record["env"])
    notifier(auto).sync()  # 只有看板调的 gh 带着令牌（假 gh 只记是否带有令牌，原值不落盘）
    assert [c["token"] for c in gh_calls(fake_gh)] == [True] * 2
    assert "secret-for-test" not in fake_gh.read_text(encoding="utf-8")


def test_notify_toml_is_protected():
    assert ".nexus/notify.toml" in scheduler.BASE


# ---------- 看板 ----------


def test_board_shows_notify_status(app_client, project, fake_gh):
    app, c = app_client
    st = c.get("/api/auto/notify").json()
    assert set(st) == {"repo", "problem", "checked", "loaded", "owner"} and st["owner"] is True and st["repo"] is None
    notify_toml(project)
    app.state.notify.sync()
    assert c.get("/api/auto/notify").json()["loaded"] is False  # 开关打开之前不读配置
    assert c.post("/api/auto/on").json()["enabled"] is True  # 人在看板上打开开关：这时读入并缓存
    st = c.get("/api/auto/notify").json()
    assert st["repo"] == REPO and st["loaded"] is True
    app.state.notify.sync()
    assert gh_calls(fake_gh) == []  # 没有需要提醒的事件：不调 gh
    assert 'api("/api/auto/notify")' in PAGE and "GitHub 提醒没发出去（不影响自动流转）" in PAGE
    assert "/api/auto/notify/confirm" not in PAGE
