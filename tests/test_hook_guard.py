"""SPEC 第 11 节：Claude 评审 hook。"""

import json
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from unittest.mock import DEFAULT, Mock

import pytest

from nexus import db as nx
from nexus import flow, hook_guard

HOOK_INPUT = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Edit",
                         "tool_input": {"file_path": "app.py"}})


def _run(project, agent="claude", db=None, hook_input=HOOK_INPUT):
    env = {k: v for k, v in os.environ.items() if k != "NEXUS_DB"}
    if db is not None:
        env["NEXUS_DB"] = str(db)
    start = time.monotonic()
    p = subprocess.run([sys.executable, "-P", "-m", "nexus.hook_guard", "--agent", agent, "--project", str(project)],
                       input=hook_input.encode("utf-8"), capture_output=True, env=env, timeout=30)
    return p, time.monotonic() - start


@pytest.fixture
def fake_git(monkeypatch):
    monkeypatch.setattr(flow, "current", lambda main: flow.Flow())  # 假 git 没有仓库，读不了 flow.toml：当作没有启用任务目录（T-107）
    git = Mock(spec=nx.GitOps)
    git.dirty.return_value = False
    git.head.return_value = "a" * 40
    git.fingerprint.return_value = "b" * 64
    return git


def test_deny_while_reviewing(dbp, fake_git, tmp_path):
    tid = nx.create_task(dbp, "x", "y")
    nx.claim(dbp, fake_git, "codex", tid)
    fake_git.dirty.return_value = True
    nx.submit(dbp, fake_git, "codex", tid, "done")
    nx.claim(dbp, fake_git, "claude", tid)

    p, elapsed = _run(tmp_path, db=dbp)
    assert p.returncode == 0, p.stderr
    out = json.loads(p.stdout.decode("ascii"))["hookSpecificOutput"]
    assert out["hookEventName"] == "PreToolUse" and out["permissionDecision"] == "deny"
    assert out["permissionDecisionReason"] == "你正在评审 T-001，评审者不能修改文件"
    assert elapsed < 1.0 or os.environ.get("CI")  # SPEC：单次 1 秒内

    # 其他 agent 不受影响
    p, _ = _run(tmp_path, agent="codex", db=dbp)
    assert p.returncode == 0 and p.stdout == b""


def test_allow_when_not_reviewing(dbp, fake_git, tmp_path):
    tid = nx.create_task(dbp, "x", "y")
    nx.claim(dbp, fake_git, "claude", tid)  # claude 在实现（doing），不是评审
    p, _ = _run(tmp_path, db=dbp)
    assert p.returncode == 0 and p.stdout == b""


def _assert_fail_closed(p, db):
    assert p.returncode == 0, p.stderr
    out = json.loads(p.stdout.decode("ascii"))["hookSpecificOutput"]
    assert out["hookEventName"] == "PreToolUse" and out["permissionDecision"] == "deny"
    reason = out["permissionDecisionReason"]
    assert reason.startswith("nexus 读不到任务库（") and reason.endswith("），暂时禁止改文件，请人工检查")
    error = reason.removeprefix("nexus 读不到任务库（").removesuffix("），暂时禁止改文件，请人工检查")
    diagnostic, = p.stderr.decode("utf-8").splitlines()
    assert str(db) in diagnostic and error and error in diagnostic
    return error


@pytest.mark.parametrize("explicit", [True, False])
def test_fail_closed_when_db_missing(tmp_path, explicit):
    missing = tmp_path / ("nope" if explicit else "runtime") / "nexus.db"
    p, _ = _run(tmp_path, db=missing if explicit else None)
    assert "不存在" in _assert_fail_closed(p, missing)
    assert not missing.exists() and not missing.parent.exists()


def test_fail_closed_when_db_corrupt(tmp_path):
    db = tmp_path / "corrupt.db"
    db.write_bytes(b"not a SQLite database")
    p, _ = _run(tmp_path, db=db)
    assert "not a database" in _assert_fail_closed(p, db)


@pytest.mark.parametrize("hook_input", ["{", "", '{"value": NaN}'])
def test_fail_closed_when_invalid_json(tmp_path, dbp, hook_input):
    p, _ = _run(tmp_path, db=dbp, hook_input=hook_input)
    assert "JSON" in _assert_fail_closed(p, dbp)


def test_retry_after_transient_open_error(dbp, monkeypatch):
    connect = Mock(wraps=sqlite3.connect, side_effect=[sqlite3.OperationalError("locked"), DEFAULT])
    monkeypatch.setattr(sqlite3, "connect", connect)
    assert hook_guard._reviewing_task(dbp, "claude") is None
    assert connect.call_count == 2
    for call in connect.call_args_list:
        assert call.args[0].endswith("?mode=ro")
        assert call.kwargs["uri"] and call.kwargs["timeout"] == 0.3


def test_fail_closed_when_db_locked(tmp_path, dbp, monkeypatch):
    """锁一直不放。hook 进程自己放弃、拒绝：一直卡住的话 _run 等 30 秒就报错。启动进程要多久取决于电脑忙不忙，所以不看总用时（T-116）；
    等得久不久看它怎么等：只试两次，每次交给 SQLite 的上限是 0.3 秒。"""
    with closing(sqlite3.connect(dbp)) as conn:
        # WAL 下 BEGIN EXCLUSIVE 仍允许其他连接读取。
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("BEGIN EXCLUSIVE")
        p, elapsed = _run(tmp_path, db=dbp)
        connect = Mock(wraps=sqlite3.connect)
        monkeypatch.setattr(sqlite3, "connect", connect)
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            hook_guard._reviewing_task(dbp, "claude")
    assert "locked" in _assert_fail_closed(p, dbp)
    assert elapsed >= 0.6  # 两次锁等待，每次 0.3 秒
    assert [call.kwargs["timeout"] for call in connect.call_args_list] == [0.3, 0.3]
