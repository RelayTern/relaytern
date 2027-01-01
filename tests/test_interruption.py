"""T-065。只用临时任务库和进程内的假 CLI、Git、HTTP 客户端，通知走 fake_gh。"""

import json

import pytest

from nexus import db, web
from nexus.auto import restart, scheduler, starter

from .conftest import board, together
from .test_notify import fake_gh, gh_calls, opened  # noqa: F401
from .test_restart import crash
from .test_web_startup import env, review  # noqa: F401

RECOVER = "/api/auto/tasks/T-001/recover"
STATE = "/api/auto/state"


def start(env):
    app = web.create_app(env.cfg)
    app.state.notify.startup()
    return app.state.auto, app.state.notify, board(app)


def rejected(client, reason):
    response = client.post(RECOVER)
    assert response.status_code == 400 and reason in response.json()["error"]


def test_stop_and_later_exit_each_refresh_the_board(env, dbp):
    a, _ = env.start()
    a.running = {"task": "T-001", "agent": "codex"}
    watcher = web.ChangeWatcher(dbp, a)
    try:
        assert not watcher.changed()
        a.stop()
        assert watcher.changed() and not watcher.changed()
        a.running = None
        assert watcher.changed() and not watcher.changed()
    finally:
        watcher.close()


def interrupt(env, monkeypatch, how="crash", role="review"):
    """在真正的 tick 中进入假 CLI，领取后中断。强制退出仅释放进程锁，跳过正常关停。"""
    a, n, client = start(env)
    work = env.cfg.project / "work.txt"
    monkeypatch.setattr(env.git, "dirty", work.exists)
    if role == "first":
        starter.create(a, dict(title="测试", spec="测试规格", implementer="claude", auto_start=True))
    else:
        review(env)
        if role == "implement":
            assert a.tick() == "codex review T-001"  # 原实现者为 Claude，评审不通过
            env.settings.templates["implement"] = "{task}"
    expected = "codex" if role == "review" else "claude"

    class ExitBoard(Exception):
        pass

    def fake_cli(agent, kind, settings, prompt, logfile, gen):
        assert (agent, kind, prompt) == (expected, role, "T-001")
        saved = json.loads((a.dir / restart.ACTIVE).read_text(encoding="utf-8"))
        assert {k: saved[k] for k in a.running} == a.running
        assert saved["round"] == (2 if role == "implement" else 1)
        assert not (a.dir / "active.json.tmp").exists()
        db.claim(env.cfg.db, env.git, agent, 1)
        if role != "review":
            work.write_text("尚未提交", encoding="utf-8")
        assert not client.get(STATE).json()["interrupted"]
        rejected(client, "仍在运行")
        if how == "crash":
            crash(a)
            raise ExitBoard
        if how == "stop":
            a.stop()
        elif how == "close":
            a.close()
        return "调用中止", ""

    with monkeypatch.context() as m:
        m.setattr(a, "_invoke", fake_cli)
        if how == "crash":
            with pytest.raises(ExitBoard):
                a.tick()
        else:
            a.tick()
    if how in ("crash", "close"):
        a, n, client = start(env)
    state = client.get(STATE).json()
    saved = json.loads((a.dir / restart.ACTIVE).read_text(encoding="utf-8"))
    assert state["interrupted"] == "T-001" and state["running"] is None
    assert state["interruption"] == {k: saved[k] for k in ("agent", "role", "round", "since")}
    assert a.tick() is None
    return a, n, client


@pytest.mark.parametrize("how", ["crash", "close", "stop", "exit"])
def test_review_retries_once_without_extra_round(env, monkeypatch, fake_gh, how):
    a, n, client = interrupt(env, monkeypatch, how)
    n.sync()
    n.sync()
    if how in ("crash", "close"):
        [issue] = opened(fake_gh)
        assert "T-001" in issue["body"] and "评审" in issue["body"]
    else:
        assert gh_calls(fake_gh) == []
    assert a.enabled == (how != "stop")
    replies = together(*[lambda: client.post(RECOVER)] * 2)
    assert sorted(r.status_code for r in replies) == [200, 400]
    assert a.enabled and a.state["rounds"]["T-001"] == 0
    assert a.status()["runs"] == a.status()["global"]["runs"] == 1
    assert not (a.dir / restart.ACTIVE).exists()
    assert a.tick() == "codex review T-001" and a.state["rounds"]["T-001"] == 1
    assert a.status()["runs"] == a.status()["global"]["runs"] == 2
    assert not (a.dir / restart.ACTIVE).exists()


@pytest.mark.parametrize("role", ["first", "implement"])
def test_same_implementer_keeps_work(env, monkeypatch, dbp, fake_gh, role):
    a, n, client = interrupt(env, monkeypatch, role=role)
    n.sync()
    [issue] = opened(fake_gh)
    assert scheduler.LABEL[role] in issue["body"] and "T-001" in issue["body"]
    assert client.post(RECOVER).status_code == 200
    task = a._tasks()[0]
    assert task["has_wip"] and task[scheduler.COUNT[role]] == 0
    assert db.task_detail(dbp, 1)["events"][-1]["detail"] == restart.RELEASE
    assert a.tick() == f"claude {role} T-001"
    assert (env.cfg.project / "work.txt").read_text(encoding="utf-8") == "尚未提交"
    assert a._tasks()[0]["status"] == "review"


@pytest.mark.parametrize("role", ["first", "implement", "review"])
def test_existing_t064_record_survives_upgrade(env, monkeypatch, role):
    a, _, _ = interrupt(env, monkeypatch, role=role)
    path = a.dir / restart.ACTIVE
    data = json.loads(path.read_text(encoding="utf-8"))
    old = {k: data[k] for k in ("created", "digest", "after", "agent")}
    old.update(id=1, status="reviewing" if role == "review" else "doing")
    path.write_text(json.dumps(old), encoding="utf-8")
    crash(a)
    a, _, client = start(env)
    info = client.get(STATE).json()["interruption"]
    assert info["role"] == role and info["round"] == data["round"] and info["since"]
    assert client.post(RECOVER).status_code == 200
    assert a.tick() == f"{data['agent']} {role} T-001"


@pytest.mark.parametrize("case", ["manual", "reclaim", "new_claim", "other_board"])
def test_unrelated_claim_or_missing_lock(env, monkeypatch, dbp, case):
    if case == "manual":
        a, _, client = start(env)
        review(env)
        db.claim(dbp, env.git, "codex", 1)
    else:
        a, _, client = interrupt(env, monkeypatch)
        if case == "other_board":
            a, _, client = start(env)
            assert a.lockfile is None
        else:
            if case == "new_claim":
                db.release(dbp, env.git, 1)
            db.claim(dbp, env.git, "codex", 1)
    assert not client.get(STATE).json()["interrupted"]
    rejected(client, "中断记录")
    assert a._tasks()[0]["status"] == "reviewing"


def test_claim_between_check_and_transaction(env, monkeypatch, dbp):
    a, _, client = interrupt(env, monkeypatch)
    handoff = db.handoff

    def race(*args, **kwargs):
        db.claim(dbp, env.git, "codex", 1)
        return handoff(*args, **kwargs)

    monkeypatch.setattr(db, "handoff", race)
    rejected(client, "领取状态已变化")
    assert a._tasks()[0]["status"] == "reviewing" and a.state["rounds"]["T-001"] == 1


def test_enable_failure_keeps_claim_and_one_restart_notice(env, monkeypatch, fake_gh):
    a, _, _ = interrupt(env, monkeypatch)
    crash(a)
    monkeypatch.setattr(scheduler, "load_settings", scheduler_load_failure)
    a, n, client = start(env)
    n.sync()
    [issue] = opened(fake_gh)
    assert all(word in issue["body"] for word in ("没能开启", "T-001", "评审", "释放并继续"))
    rejected(client, "配置无效")
    assert not a.enabled and a._tasks()[0]["status"] == "reviewing" and a.tick() is None


def scheduler_load_failure(project):
    raise db.NexusError("配置无效")


@pytest.mark.parametrize("content", ["{", "[]", '{"task":"T-001"}', "bad_time", "bad_round"])
def test_broken_record_blocks_recovery_and_dispatch(env, monkeypatch, dbp, content):
    a, _, client = interrupt(env, monkeypatch)
    path = a.dir / restart.ACTIVE
    if content.startswith("bad_"):
        record = json.loads(path.read_text(encoding="utf-8"))
        record.update({"since": "2026-02-31T10:00:00+00:00"} if content == "bad_time" else {"round": True})
        content = json.dumps(record)
    path.write_text(content, encoding="utf-8")
    assert "运行记录" in client.get(STATE).json()["halt"]
    rejected(client, "运行记录")
    assert a._tasks()[0]["status"] == "reviewing"
    crash(a)
    a, _, client = start(env)
    assert not a.enabled and "运行记录" in a.halt
    db.release(dbp, env.git, 1)  # 即使人工另行释放，也不能覆盖坏记录
    assert client.post("/api/auto/on").status_code == 400
    assert a.tick() is None and not env.calls and path.read_text(encoding="utf-8") == content


def test_record_corrupted_during_call_blocks_quota_release(env, monkeypatch, dbp):
    a, _, client = start(env)
    starter.create(a, dict(title="测试", spec="规格", implementer="claude", auto_start=True))

    def cli(*args):
        db.claim(dbp, env.git, "claude", 1)
        (a.dir / restart.ACTIVE).write_text("{", encoding="utf-8")
        return "调用失败", ""

    monkeypatch.setattr(a, "_invoke", cli)
    monkeypatch.setattr(scheduler.quota, "after", lambda *args: pytest.fail("坏记录不能触发额度释放"))
    a.tick()
    assert not a.enabled and a._tasks()[0]["status"] == "doing"
    rejected(client, "运行记录")


@pytest.mark.parametrize("recover", [False, True])
def test_write_failure_never_launches_or_releases(env, monkeypatch, recover):
    if recover:
        a, _, client = interrupt(env, monkeypatch)
    else:
        review(env)
        a, _, client = start(env)
    tmp = a.dir / "active.json.tmp"
    tmp.mkdir()  # 跨平台制造临时文件不可写
    if recover:
        rejected(client, "写入失败")
    assert a.tick() is None and not env.calls and not a.enabled
    assert "写入失败" in client.get(STATE).json()["halt"]
    assert a._tasks()[0]["status"] == ("reviewing" if recover else "review")
    assert a.status()["runs"] == int(recover)
