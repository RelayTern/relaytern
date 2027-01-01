"""T-063 通过看板接口设置分工，调度到调用边界。仅使用临时任务库和数据目录，无外部进程。"""

import json
from types import SimpleNamespace

import pytest

from nexus import config, db, flow as rules, web  # 下面的 fixture 也叫 flow
from nexus.auto import quota, scheduler, starter

from .conftest import board

CREATE = "/api/auto/tasks"
EDIT = CREATE + "/T-001/start"
BODY = {"title": "指定评审", "spec": "规格", "implementer": "codex", "reviewer": "claude", "auto_start": True}


@pytest.fixture
def flow(tmp_path, dbp, nexus_data, monkeypatch):
    project = tmp_path / "demo"
    project.mkdir()
    settings = scheduler.Settings(
        reviewer_order=("agy", "codex", "claude"),
        commands={(a, r): (a,) for a in config.AGENTS for r in ("implement", "review")},
        templates={r: "{task}" for r in ("first", "implement", "review")},
    )
    monkeypatch.setattr(scheduler, "load_settings", lambda _: settings)
    monkeypatch.setattr(scheduler.agents, "locate", lambda name, _: (name, None))
    monkeypatch.setattr(web.chat_routes, "mount", lambda *_: SimpleNamespace(data=SimpleNamespace(root=nexus_data), general=None))
    monkeypatch.setattr(web.auto_routes.notify, "mount", lambda *_: None)
    monkeypatch.setattr(web.auto_routes, "Auto", lambda *args: scheduler.Auto(*args, interval=None))
    app = web.create_app(config.Config(project=project, db=dbp, agent=None, stale_min=45, web_port=8765))
    auto = app.state.auto
    auto.git = SimpleNamespace(dirty=lambda: False, head=lambda: "base", fingerprint=lambda: "fp", handoff_packet=lambda *_: "")
    monkeypatch.setattr(rules, "current", lambda _: rules.Flow())  # 假 git 没有仓库，读不了 flow.toml：当作没有启用任务目录（T-107）
    monkeypatch.setattr(rules, "rules", lambda _: SimpleNamespace(toml=lambda rel: None))  # 同上，读不了 auto.toml：当作没有配置 [tests]（T-123）
    auto._guard = lambda *_: "base"
    monkeypatch.setattr(scheduler, "local_state", lambda _: None)  # 同上，只交给上面换掉的 _guard（T-154）
    calls = []

    def invoke(agent, role, settings, prompt, logfile, gen):
        calls.append((agent, role))
        db.claim(dbp, auto.git, agent, prompt)
        if role == "review":
            db.submit(dbp, auto.git, agent, prompt, "请修改", verdict="fail", findings="修改")
        else:
            db.submit(dbp, auto.git, agent, prompt, "完成")
        return None, ""

    auto._invoke = invoke
    auto.enable(True)
    with board(app) as c:
        yield auto, c, calls


def test_pin_survives_new_tasks_and_rework(flow):
    auto, c, calls = flow
    assert c.post(CREATE, json=BODY).json()["reviewer"] == "claude"
    assert auto.tick() == "codex first T-001"
    assert c.post(CREATE, json={**BODY, "reviewer": "auto"}).status_code == 200
    assert auto.tick() == "claude review T-001"
    assert c.post(EDIT, json={"reviewer": "auto"}).status_code == 400
    assert c.post(CREATE, json=BODY).status_code == 200
    assert auto.tick() == "codex implement T-001"
    assert auto.tick() == "claude review T-001"
    assert calls == [("codex", "first"), ("claude", "review"), ("codex", "implement"), ("claude", "review")]


@pytest.mark.parametrize("reviewer", ["agy", "codex", "unknown", "", None, [], 1])
def test_invalid_review_never_creates_task(flow, reviewer):
    auto, c, calls = flow
    res = c.post(CREATE, json={**BODY, "reviewer": reviewer, "auto_start": False})
    assert res.status_code == 400 and "评审者" in res.json()["error"]
    if reviewer == "codex":
        assert "不能与实现者相同" in res.json()["error"]
    assert not auto._tasks() and not starter.read(auto)


def test_edit_windows_and_cancel_preserve_review(flow):
    auto, c, calls = flow
    assert c.post(CREATE, json={**BODY, "auto_start": False}).status_code == 200
    assert auto.tick() is None
    assert c.post(EDIT, json={"auto_start": True, "implementer": "codex"}).status_code == 200
    assert c.post(EDIT, json={"reviewer": "codex"}).status_code == 400
    assert c.post(EDIT, json={"auto_start": False}).status_code == 200
    assert auto.tick() is None
    assert c.get("/api/auto/state").json()["assignments"]["T-001"]["reviewer"] == "claude"
    db.claim(auto.db, auto.git, "codex", 1)
    assert c.post(EDIT, json={"auto_start": True, "implementer": "codex"}).status_code == 400
    assert c.post(EDIT, json={"reviewer": "auto"}).status_code == 200
    db.submit(auto.db, auto.git, "codex", 1, "完成")
    assert c.post(EDIT, json={"reviewer": "claude"}).status_code == 200
    db.claim(auto.db, auto.git, "claude", 1)
    assert c.post(EDIT, json={"reviewer": "auto"}).status_code == 400
    db.release(auto.db, auto.git, 1)
    assert c.post(EDIT, json={"reviewer": "auto"}).status_code == 400
    assert auto.tick() == "claude review T-001"


@pytest.mark.parametrize("review", [{}, {"reviewer": "auto"}])
def test_legacy_record_and_auto_follow_order(flow, review):
    auto, c, calls = flow
    assert c.post(CREATE, json={**{k: v for k, v in BODY.items() if k != "reviewer"}, **review}).status_code == 200
    assert set(starter.read(auto)["T-001"]) == {"agent", "hash", "created_at"}
    assert auto.tick() == "codex first T-001"
    assert auto.tick() == "claude review T-001"


@pytest.mark.parametrize("reason", ["missing", "manual", "not_found", "implemented"])
def test_unavailable_pin_pauses_without_fallback(flow, monkeypatch, reason):
    auto, c, calls = flow
    assert c.post(CREATE, json=BODY).status_code == 200
    who = "claude" if reason == "implemented" else "codex"
    db.claim(auto.db, auto.git, who, 1)
    db.submit(auto.db, auto.git, who, 1, "完成")
    if reason == "missing":
        del auto.settings.commands["claude", "review"]
    elif reason == "manual":
        db.set_agent_limit(auto.db, "claude", "2099-01-01T00:00:00+00:00", "人工")
    elif reason == "not_found":
        monkeypatch.setattr(quota.agents, "locate", lambda n, _: (None, "找不到") if n == "claude" else (n, None))
    assert auto.tick() is None and not calls
    assert "更换评审者" in auto.status()["tasks"]["T-001"]["paused"]
    auto.running = {"task": "T-002", "role": "first"}
    assert c.post(EDIT, json={"reviewer": "auto"}).status_code == 400
    auto.running = None
    assert c.post(EDIT, json={"reviewer": who}).status_code == 400
    assert c.post(EDIT, json={"reviewer": "auto"}).status_code == 200
    assert "T-001" not in auto.state["paused"]


def test_busy_pin_queues_and_can_still_be_changed(flow):
    """T-100：指定的评审者正忙时排队，不换人、不暂停；还没评审过的任务排队期间照常可以改派。"""
    auto, c, calls = flow
    assert c.post(CREATE, json=BODY).status_code == 200
    assert auto.tick() == "codex first T-001"
    with quota.shared.try_hold(auto.root, "claude", {"project": "其他", "key": "其他", "task": "T-002"}):
        assert auto.tick() is None and calls == [("codex", "first")]
        st = c.get("/api/auto/state").json()
        assert not st["tasks"].get("T-001", {}).get("paused") and st["waiting"]["T-001"]["agent"] == "claude"
        assert st["assignments"]["T-001"]["can_review"]
    assert auto.tick() == "claude review T-001"


def test_detected_quota_waits_for_same_reviewer(flow):
    auto, c, calls = flow
    assert c.post(CREATE, json={**BODY, "reviewer": "claude"}).status_code == 200
    assert auto.tick() == "codex first T-001"
    invoke = auto._invoke
    hit = {"is_error": True, "api_error_status": 429, "api_error": "usage_limit_reached"}
    auto._invoke = lambda *_: ("额度用完", json.dumps(hit))
    assert auto.tick() == "claude review T-001"
    auto._invoke = invoke
    assert auto.tick() is None and not auto.status()["tasks"]["T-001"]["paused"]
    db.set_agent_limit(auto.db, "claude", None, None)
    assert auto.tick() == "claude review T-001"


def test_pin_revalidated_on_read(flow):
    auto, c, calls = flow
    assert c.post(CREATE, json=BODY).status_code == 200
    marks = starter.read(auto)
    marks["T-001"]["reviewer"] = "codex"
    (auto.dir / "starts.json").write_text(json.dumps(marks), encoding="utf-8")
    assert auto.tick() is None and not auto.enabled and "不能与实现者相同" in auto.halt

def test_failed_review_reassigns_without_reset(flow):
    auto, c, calls = flow
    assert c.post(CREATE, json=BODY).status_code == 200
    assert c.post(EDIT, json={"reviewer": "agy"}).status_code == 400
    auto.tick()
    invoke = auto._invoke

    def fail(*args):
        db.claim(auto.db, auto.git, "claude", 1)
        db.handoff(auto.db, auto.git, "claude", 1, "调用失败")
        return "调用失败", ""

    auto._invoke = fail
    auto.tick()
    auto._invoke = invoke

    def editable():
        return c.get("/api/auto/state").json()["assignments"]["T-001"]["can_review"]

    assert editable()
    auto.running = {"task": "T-002", "role": "first"}
    assert not editable() and c.post(EDIT, json={"reviewer": "auto"}).status_code == 400
    auto.running = None
    assert c.post(EDIT, json={"reviewer": "auto"}).status_code == 200
    task = auto.status()["tasks"]["T-001"]
    assert not task["paused"] and task["rounds"] == 1
    auto._pause("T-001", "已达自动轮数上限")
    assert not editable() and c.post(EDIT, json={"reviewer": "claude"}).status_code == 400
    with auto.cond:
        auto._update(lambda st: st["paused"].clear())
    assert auto.tick() == "claude review T-001"
    assert auto.status()["tasks"]["T-001"]["rounds"] == 2


def test_old_agy_assignment_does_not_stop_other_tasks(flow):
    auto, c, calls = flow
    c.post(CREATE, json=BODY)
    marks = starter.read(auto)
    marks["T-001"]["reviewer"] = "agy"
    (auto.dir / "starts.json").write_text(json.dumps(marks), encoding="utf-8")
    assert auto.tick() == "codex first T-001"
    assert auto.tick() is None and auto.enabled
    assert "后台只读命令待修复" in auto.state["paused"]["T-001"]
    assert c.post(EDIT, json={"reviewer": "claude"}).status_code == 200
    assert auto.tick() == "claude review T-001"
