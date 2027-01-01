"""首次实现的五小时额度、Claude 启动参数和自动调用的用量。只启动测试替身。"""

import json
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from nexus import auto_config, calls, cli_output
from nexus.auto import scheduler, usage
from nexus.chat import agents
from nexus.db import NexusError
from .conftest import commit_all
from .test_api import cipher  # noqa: F401
from .test_auto import calls as launched, fake_clis, make, project  # noqa: F401
from .test_auto_start import first_md, new  # noqa: F401
from .test_spend import pay  # noqa: F401

WINDOW = "CLAUDE_CODE_AUTO_COMPACT_WINDOW"
TOKENS = {"input_tokens": 37, "cache_creation_input_tokens": 11, "cache_read_input_tokens": 23, "output_tokens": 7}


def snapshot(auto, agent, left, seconds=3600):
    reset = (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat() if seconds is not None else None
    usage._save(auto.root, agent, {"windows": {"5h": {"remaining": left, "reset": reset}, "weekly": {"remaining": 3, "reset": reset}}})
    return reset


def configure(project, lines):
    path = project / ".nexus/auto.toml"
    path.write_text(path.read_text(encoding="utf-8").replace("[auto]", "[auto]\n" + lines, 1), encoding="utf-8")
    commit_all(project, "test settings")


@pytest.mark.parametrize("key,value", [("first_max_used_percent", -1), ("first_max_used_percent", 101),
                                       ("claude_auto_compact_window", 0), ("claude_auto_compact_window", "true")])
def test_invalid_settings(project, key, value):
    configure(project, f"{key} = {value}")
    with pytest.raises(NexusError, match=key):
        scheduler.load_settings(project)


@pytest.fixture
def limited(first_md, project):
    configure(project, "first_max_used_percent = 50")


@pytest.mark.parametrize("left", [0, 40])
def test_default_does_not_gate_first(first_md, make, monkeypatch, left):
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    auto = make()
    new(auto)
    snapshot(auto, "claude", left)
    assert auto.board_status()["first_wait"] == {}
    assert auto.tick() == "claude first T-001"


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_wait_until_reset_without_spending_runs(limited, make, tmp_path, monkeypatch, agent):
    monkeypatch.setenv(f"FAKE_AUTO_{agent.upper()}", "submit")
    auto = make()
    new(auto, agent)
    reset = snapshot(auto, agent, 40)
    assert auto.board_status()["first_wait"] == {agent: {"used": 60, "limit": 50, "reset": reset}}
    assert auto.tick() is None and auto.tick() is None and not launched(tmp_path)
    assert auto.status()["runs"] == auto.status()["global"]["runs"] == 0
    assert not any(auto.state[k] for k in ("rounds", "quota", "paused"))
    monkeypatch.setattr(usage, "time", SimpleNamespace(time=lambda: datetime.fromisoformat(reset).timestamp() + 1))
    assert auto.board_status()["first_wait"] == {}
    assert auto.tick() == f"{agent} first T-001"


def test_wait_does_not_block_another_first_review_or_rework(limited, make, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "submit")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "fail")
    auto = make()
    new(auto, "claude")
    new(auto, "codex")
    snapshot(auto, "claude", 20)
    snapshot(auto, "codex", 50)
    assert auto.tick() == "codex first T-002"
    snapshot(auto, "codex", 10)
    assert auto.tick() == "claude review T-002"
    assert auto.tick() == "codex implement T-002"


def test_api_ignores_subscription_quota(pay, limited, make, monkeypatch):
    pay.use("claude")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    auto = make()
    new(auto)
    snapshot(auto, "claude", 2)
    assert auto.board_status()["first_wait"] == {}
    assert auto.tick() == "claude first T-001"


@pytest.mark.parametrize("custom", [True, False])
def test_settings_and_child_env(first_md, project, make, monkeypatch, custom):
    if custom:
        configure(project, "claude_auto_compact_window = 135000\nfirst_max_used_percent = 65")
    auto = make()
    expected = 135000 if custom else 200000
    assert auto_config.project_window(project) == expected
    assert auto.settings.first_max_used_percent == (65 if custom else 100)
    monkeypatch.setenv(WINDOW, "999")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    envs, tree = [], agents.Tree

    def spy(argv, cwd, stdin, chat, *extra):
        envs.append(dict(*extra))
        return tree(argv, cwd, stdin, chat, *extra)

    monkeypatch.setattr(agents, "Tree", spy)
    new(auto)
    snapshot(auto, "claude", 35 if custom else 50)
    assert auto.tick() == "claude first T-001" and auto.tick() == "codex review T-001"
    assert envs == [{WINDOW: str(expected)}, {}] and os.environ[WINDOW] == "999"


def test_invalid_or_missing_reset_never_blocks_forever(make):
    auto = make()
    assert not usage.wait_first(auto.root, "claude", 50)
    snapshot(auto, "claude", 10, seconds=None)
    assert not usage.wait_first(auto.root, "claude", 50)
    snapshot(auto, "claude", False)
    assert not usage.wait_first(auto.root, "claude", 50)


def test_quota_changed_after_selection(limited, make, tmp_path, monkeypatch):
    auto = make()
    new(auto)
    launch = auto._launch

    def after_selection(*args):
        snapshot(auto, "claude", 49)
        return launch(*args)

    monkeypatch.setattr(auto, "_launch", after_selection)
    assert auto.tick() is None and not launched(tmp_path)
    assert auto.status()["runs"] == auto.status()["global"]["runs"] == 0


def test_success_failure_and_no_output_append_to_same_log(make, tmp_path, monkeypatch):
    auto = make()
    log = tmp_path / "1-claude.log"
    path = tmp_path / "calls.json"
    path.write_text(json.dumps({log.name: ["旧记录"]}), encoding="utf-8")

    def invoke():
        return auto._invoke("claude", "first", auto.settings, "T-001", log, auto.calls.gen)[0]

    monkeypatch.setenv("FAKE_AUTO_USAGE_CLAUDE", json.dumps(TOKENS))
    assert not invoke()
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "quota")
    monkeypatch.setenv("FAKE_AUTO_QUOTA", json.dumps({"type": "result", "is_error": True, "usage": TOKENS, "result": "private"}))
    assert invoke()
    monkeypatch.setenv("FAKE_AUTO_QUOTA", "private")
    assert invoke()
    data = json.loads(path.read_text(encoding="utf-8"))
    assert "private" not in str(data) and len(calls.shown(tmp_path)["calls"][log.name]) == 4
    assert data["usage"][log.name] == [None, {"success": True, **TOKENS}, {"success": False, **TOKENS},
                                      {"success": False, **dict.fromkeys(TOKENS)}]


def test_partial_outputs_and_cached_input():
    def failed(agent, *events):
        out = "\n".join(map(json.dumps, events)) + "\n{"
        return cli_output.summary(agent, "", out, None)[1]

    message = {"type": "assistant", "message": {"id": "1", "usage": TOKENS}}
    assert failed("claude", message, message) == {"success": False, **TOKENS}
    event = {"type": "result", "usage": TOKENS}
    assert failed("claude", message, event, event) == {"success": False, **TOKENS}
    turn = {"type": "turn.completed", "usage": {"input_tokens": 40, "cached_input_tokens": 10, "output_tokens": 3}}
    assert failed("codex", turn, turn, {"type": "error"}) == {
        "success": False, "input_tokens": 60, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 20, "output_tokens": 6}
    invalid = {"type": "turn.completed", "usage": {**turn["usage"], "input_tokens": 5}}
    assert failed("codex", turn, invalid)["input_tokens"] is None  # 单轮负数不能抵消其他轮的输入
    bad = {"type": "result", "usage": {**TOKENS, "input_tokens": True, "output_tokens": -2}}
    assert failed("claude", bad) == {"success": False, **TOKENS, "input_tokens": None, "output_tokens": None}
