"""SPEC 第 8 节：Web 看板 API（TestClient + 临时仓库 + 临时数据库）。"""

import re
import sqlite3

import pytest

from nexus import config, db as nx, web

from .conftest import board, commit_all

CJK = re.compile(r"[一-鿿]")


@pytest.fixture
def client(repo, dbp):
    cfg = config.Config(project=repo, db=dbp, agent=None, stale_min=45, web_port=8765)
    with board(web.create_app(cfg)) as c:
        yield c


def _ok(resp):
    assert resp.status_code == 200, resp.text
    return resp.json()


def _bad(resp):
    assert resp.status_code == 400, resp.text
    msg = resp.json()["error"]
    assert CJK.search(msg), msg
    return msg


def _task(client, tid):
    return _ok(client.get(f"/api/tasks/{tid}"))["task"]


def _new(client, title="任务"):
    return _ok(client.post("/api/tasks", json={"title": title, "spec": "## 需求\n\n## 验收标准\n- 通过"}))["id"]


def _to_review(client, dbp, gitops, repo):
    tid = _new(client)
    nx.claim(dbp, gitops, "codex", tid)
    (repo / "app.py").write_text("print('hi')\n", encoding="utf-8")
    nx.submit(dbp, gitops, "codex", tid, "完成")
    return tid


def _to_approve(client, dbp, gitops, repo):
    tid = _to_review(client, dbp, gitops, repo)
    nx.claim(dbp, gitops, "claude", tid)
    nx.submit(dbp, gitops, "claude", tid, "通过", verdict="pass")
    return tid


def test_index_served(client):
    r = client.get("/")
    assert r.status_code == 200 and "<title>RelayTern 接力燕鸥</title>" in r.text and "text/html" in r.headers["content-type"]
    assert "nexus-${projectName}_nexus" in r.text and "先确认返回的项目名与当前工作区一致" in r.text
    assert "http://" not in r.text.split("<script>")[0].replace("http://127.0.0.1", "")  # 无外部 CDN


def test_create_task(client):
    res = _ok(client.post("/api/tasks", json={"title": "加登录", "spec": "## 需求\n登录"}))
    assert res == {"id": 1, "key": "T-001"}
    _bad(client.post("/api/tasks", json={"title": "  ", "spec": "x"}))
    _bad(client.post("/api/tasks", json={"title": "x", "spec": ""}))


def test_state_structure(client, dbp, gitops):
    s = _ok(client.get("/api/state"))
    assert set(s) >= {"tasks", "agents", "in_flight", "project_name", "now", "stale_min"}
    assert s["project_name"] == "repo"
    assert s["tasks"] == [] and s["in_flight"] is None
    assert [a["name"] for a in s["agents"]] == ["codex", "claude", "agy"]
    assert all(set(a) >= {"last_seen_at", "limited_until", "memo"} for a in s["agents"])

    tid = _new(client, "第一个")
    nx.claim(dbp, gitops, "codex", tid)
    nx.touch_agent(dbp, "codex")
    s = _ok(client.get("/api/state"))
    t = s["tasks"][0]
    assert (t["key"], t["status"], t["owner"], t["stale"], t["tamper"]) == ("T-001", "doing", "codex", False, False)
    assert s["in_flight"]["id"] == tid
    assert s["agents"][0]["last_seen_at"]


def test_state_uses_name_override_for_antigravity_service(repo, dbp):
    project = repo.rename(repo.with_name("中文项目"))
    cfg = config.Config(project=project, db=dbp, agent=None, stale_min=45, web_port=8765)
    with board(web.create_app(cfg, name="Demo App 2!")) as client:
        state = _ok(client.get("/api/state"))
    assert state["project_name"] == "demo-app-2"
    assert state["project"] == str(project)


def test_task_detail(client, dbp, gitops, repo):
    tid = _to_review(client, dbp, gitops, repo)
    d = _ok(client.get("/api/tasks/T-001"))
    assert d["task"]["id"] == tid and d["task"]["key"] == "T-001"
    assert [n["kind"] for n in d["notes"]] == ["summary"]
    assert [e["action"] for e in d["events"]] == ["create", "claim", "submit"]
    assert "+print('hi')" in d["packet"]
    _bad(client.get("/api/tasks/99"))
    _bad(client.get("/api/tasks/abc"))


def test_task_detail_packet_param(client, dbp, gitops, repo, monkeypatch):
    """packet=0 不生成交接包（不调用 handoff_packet），packet 为 null，其余与默认请求一致；只接受 0 或 1。"""
    _to_review(client, dbp, gitops, repo)
    calls = []
    monkeypatch.setattr(web.Git, "handoff_packet", lambda self, task, notes: calls.append(task["id"]) or "替身交接包")
    full = _ok(client.get("/api/tasks/T-001"))
    assert full["packet"] == "替身交接包" and calls == [1]
    assert _ok(client.get("/api/tasks/T-001?packet=1")) == full and calls == [1, 1]
    lite = _ok(client.get("/api/tasks/T-001?packet=0"))
    assert calls == [1, 1] and lite["packet"] is None
    assert {k: lite[k] for k in ("task", "notes", "events")} == {k: full[k] for k in ("task", "notes", "events")}
    for bad in ("2", "", "true", "01", "-1", "0 "):
        _bad(client.get("/api/tasks/T-001", params={"packet": bad}))
    _bad(client.get("/api/tasks/99?packet=0"))
    assert calls == [1, 1]


def test_trails_group_events_by_task_without_detail(client, dbp, gitops, repo):
    """T-077 接力线：GET /api/trails 一次返回所有任务的事件，按任务号分组、按先后排列，只有六个字段；不属于任务的事件不返回。"""
    assert _ok(client.get("/api/trails")) == {}
    tid = _to_approve(client, dbp, gitops, repo)
    nx.reject(dbp, tid, "打回的原因")
    other = _new(client, "另一个")
    _ok(client.post("/api/agents/codex", json={"limited_until": "2030-01-01T09:00:00+08:00", "memo": "额度用完"}))
    before = _ok(client.get(f"/api/tasks/{tid}"))["events"]
    trails = _ok(client.get("/api/trails"))
    key = nx.fmt_id(tid)
    assert list(trails) == [key, nx.fmt_id(other)]
    assert [(e["actor"], e["action"], e["from_status"], e["to_status"]) for e in trails[key]] == [
        ("human", "create", None, "todo"), ("codex", "claim", "todo", "doing"), ("codex", "submit", "doing", "review"),
        ("claude", "claim", "review", "reviewing"), ("claude", "review_pass", "reviewing", "approve"), ("human", "reject", "approve", "todo")]
    assert all(set(e) == {"actor", "action", "from_status", "to_status", "created_at", "via"} for events in trails.values() for e in events)
    assert [e["created_at"] for e in trails[key]] == [e["created_at"] for e in before]
    assert "打回的原因" not in client.get("/api/trails").text
    assert _ok(client.get(f"/api/tasks/{tid}"))["events"] == before  # 只读：没有新增事件
    assert client.post("/api/trails", json={}).status_code == 405


def test_tamper_flag(client, dbp, gitops, repo):
    tid = _to_review(client, dbp, gitops, repo)
    nx.claim(dbp, gitops, "claude", tid)
    (repo / "app.py").write_text("print('tampered')\n", encoding="utf-8")
    with pytest.raises(nx.NexusError):
        nx.submit(dbp, gitops, "claude", tid, "看过", verdict="pass")
    assert _ok(client.get("/api/state"))["tasks"][0]["tamper"] is True
    assert _task(client, tid)["tamper"] is True
    # 人工释放后重新领取，标记清除
    _ok(client.post(f"/api/tasks/{tid}/release", json={}))
    nx.claim(dbp, gitops, "agy", tid)
    assert _task(client, tid)["tamper"] is False


def test_tamper_recovered_after_successful_submit(client, dbp, gitops, repo):
    tid = _to_review(client, dbp, gitops, repo)
    nx.claim(dbp, gitops, "claude", tid)
    (repo / "app.py").write_text("print('tampered')\n", encoding="utf-8")
    with pytest.raises(nx.NexusError):
        nx.submit(dbp, gitops, "claude", tid, "看过", verdict="pass")
    t = _ok(client.get("/api/state"))["tasks"][0]
    assert (t["tamper"], t["tamper_recovered"]) == (True, False)
    # 恢复工作区后再次提交，通过指纹校验
    (repo / "app.py").write_text("print('hi')\n", encoding="utf-8")
    nx.submit(dbp, gitops, "claude", tid, "通过", verdict="pass")
    t = _ok(client.get("/api/state"))["tasks"][0]
    assert (t["status"], t["tamper"], t["tamper_recovered"]) == ("approve", True, True)
    assert _task(client, tid)["tamper_recovered"] is True


def test_release(client, dbp, gitops):
    tid = _new(client)
    assert "不能" in _bad(client.post(f"/api/tasks/{tid}/release"))  # todo 不能释放
    nx.claim(dbp, gitops, "codex", tid)
    t = _ok(client.post(f"/api/tasks/{tid}/release", json={"reason": "codex 卡住了"}))
    assert (t["status"], t["owner"]) == ("todo", None)
    events = _ok(client.get(f"/api/tasks/{tid}"))["events"]
    assert (events[-1]["actor"], events[-1]["detail"]) == ("human", "codex 卡住了")


def test_block_and_unblock(client):
    tid = _new(client)
    _bad(client.post(f"/api/tasks/{tid}/unblock"))  # todo 不能解除阻塞
    t = _ok(client.post(f"/api/tasks/T-{tid:03d}/block", json={"reason": "等确认"}))
    assert t["status"] == "blocked"
    _bad(client.post(f"/api/tasks/{tid}/block"))  # 已阻塞
    assert _ok(client.post(f"/api/tasks/{tid}/unblock"))["status"] == "todo"


def test_done(client, dbp, gitops, repo):
    tid = _to_approve(client, dbp, gitops, repo)
    assert "commit" in _bad(client.post(f"/api/tasks/{tid}/done"))  # 工作区未提交
    commit_all(repo, "人工提交")
    t = _ok(client.post(f"/api/tasks/{tid}/done"))
    assert (t["status"], t["done_commit"]) == ("done", gitops.head())
    _bad(client.post(f"/api/tasks/{tid}/block"))  # done 不能阻塞


def test_reject(client, dbp, gitops, repo):
    tid = _to_approve(client, dbp, gitops, repo)
    other = _new(client, "另一个")
    _bad(client.post(f"/api/tasks/{other}/reject"))  # todo 不能打回
    assert _ok(client.post(f"/api/tasks/{tid}/reject", json={"reason": "方向不对"}))["status"] == "todo"


def test_unknown_action(client):
    tid = _new(client)
    assert "未知操作" in _bad(client.post(f"/api/tasks/{tid}/explode"))


def test_agent_limit(client):
    _ok(client.post("/api/agents/codex", json={"limited_until": "2030-01-01T09:00:00+08:00", "memo": "额度用完"}))
    codex = _ok(client.get("/api/state"))["agents"][0]
    assert (codex["limited_until"], codex["memo"]) == ("2030-01-01T09:00:00+08:00", "额度用完")
    _ok(client.post("/api/agents/codex", json={"limited_until": "", "memo": ""}))
    codex = _ok(client.get("/api/state"))["agents"][0]
    assert (codex["limited_until"], codex["memo"]) == (None, None)
    _bad(client.post("/api/agents/codex", json={"limited_until": "明天早上"}))
    _bad(client.post("/api/agents/gpt", json={"limited_until": None}))


def test_change_watcher_detects_writes_from_other_connections(dbp):
    w = web.ChangeWatcher(dbp)
    try:
        assert w.changed() is False
        nx.create_task(dbp, "x", "y")  # 另一个连接提交写入
        assert w.changed() is True
        assert w.changed() is False  # 只报告一次
        nx.touch_agent(dbp, "claude")
        nx.block(dbp, None, 1)  # todo→blocked 不需要 git
        assert w.changed() is True
    finally:
        w.close()


@pytest.mark.parametrize("where", ["no-such-dir/nexus.db", "nexus.db"])
def test_state_and_stream_do_not_create_missing_db(repo, tmp_path, where):
    """T-011 评审修复：任务库文件不存在时 GET /api/state、/api/stream 和 /api/trails 返回 404，不建库、不建目录；只读路径只用只读连接。"""
    path = tmp_path / "board" / where
    (tmp_path / "board").mkdir()  # 库所在的目录：存在（nexus.db）或不存在（no-such-dir/nexus.db）
    before = sorted(p.name for p in (tmp_path / "board").rglob("*"))
    cfg = config.Config(project=repo, db=path, agent=None, stale_min=45, web_port=8765)
    with board(web.create_app(cfg)) as c:
        for url in ("/api/state", "/api/stream", "/api/trails", "/api/state"):
            res = c.get(url)
            assert res.status_code == 404 and "任务库" in res.json()["detail"] and "不存在" in res.json()["detail"], res.text
    for read in (lambda: nx.list_tasks(path, "", "all"), lambda: web.ChangeWatcher(path)):
        with pytest.raises(sqlite3.OperationalError):
            read()
    assert not path.exists() and sorted(p.name for p in (tmp_path / "board").rglob("*")) == before  # 没有库、-wal、-shm 或新目录
    nx.init_db(path)  # 建库只在启动时
    with board(web.create_app(cfg)) as c:
        assert c.get("/api/state").status_code == 200
