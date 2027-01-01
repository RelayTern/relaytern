"""专用密钥（T-135，nexus/auth.py）：接口归类、逐项授权、作废、推送限制、via、旧库升级、密钥只出现一次。"""

import http.client
import json
import re
import sqlite3
import subprocess
import time
from contextlib import closing

import pytest
from fastapi.testclient import TestClient
from starlette.middleware import Middleware
from starlette.responses import JSONResponse

from nexus import asks, auth, hub, projects, push
from nexus import db as nx
from nexus.chat import routes
from nexus.tools import launch
from tests.conftest import board, git, init_repo
from tests.test_auth import BASE, all_routes, app, serving, visitor  # noqa: F401  app 是 fixture
from tests.test_project_actions import fake_init, write_root  # noqa: F401  fake_init 是 fixture
from tests.test_push import isolated_env  # noqa: F401  不受本机 git 配置影响

# T-135 规格第 3 条的表，和 auth.TABLE 分开写：改了归类，这里也要跟着改。每个会改变状态的接口都要在这里，* 是一段路径
EXPECT = {
    "allow": """POST:/api/tasks POST:/api/chat/messages/*/import POST:/api/chat/messages POST:/api/auto/on POST:/api/auto/off POST:/api/auto/stop
                POST:/api/auto/tasks/*/resume POST:/api/auto/tasks/*/recover POST:/api/auto/tasks/*/test POST:/api/auto/check POST:/api/tasks/*/reject
                POST:/api/tasks/*/block POST:/api/tasks/*/unblock POST:/api/tasks/*/prepare POST:/api/hub/projects/*/start POST:/api/tasks/*/sync
                POST:/api/auto/tasks POST:/api/auto/tasks/*/start POST:/api/auto/check/clean POST:/api/tasks/*/release POST:/api/tasks/*/sync-rules
                POST:/api/tasks/*/commit POST:/api/tasks/*/done POST:/api/tasks/*/rereview POST:/api/chat/groups POST:/api/chat/pause POST:/api/chat/resume POST:/api/chat/stop
                POST:/api/asks POST:/api/hub/doctor POST:/api/hub/attach/preview""",
    "push": "POST:/api/push",
    "project": "POST:/api/chat/messages/*/create_project POST:/api/hub/attach POST:/api/hub/create",
    "limits": "POST:/api/agents/*",
    "parallel": "POST:/api/auto/parallel",
    "board": "POST:/api/hub/restart POST:/api/hub/stop",
    "sessions": "DELETE:/api/chat/groups",
    "records": "POST:/api/auto/clean",
    "owner": """POST:/api/auth/keys POST:/api/auth/keys/*/grant POST:/api/auth/keys/*/revoke POST:/api/auth/logout
                POST:/api/tasks/*/clean POST:/api/asks/*/dismiss POST:/api/hub/work-root POST:/api/reply-lang
                POST:/api/connections POST:/api/connections/*/edit POST:/api/connections/*/key POST:/api/connections/*/delete
                POST:/api/connections/*/try POST:/api/connections/use""",
}  # commit、done 到得了接口，条件够不够由 nexus/asks.py 判断（test_asks.py）
KINDS = {entry: kind for kind, entries in EXPECT.items() for entry in entries.split()}


def bearer(app, key, **headers) -> TestClient:  # 其他程序：不带 Origin，也没有 Cookie
    return TestClient(app, base_url=BASE, headers={"Authorization": f"Bearer {key}", **headers})


def make_key(app, name="Jarvis", *grants) -> tuple[int, str]:
    made = app.state.auth.create_key(name)
    for grant in grants:
        app.state.auth.change_key(made["id"], grant, True)
    return made["id"], made["key"]


def browser(app, key) -> TestClient:  # 在登录页输入密钥的浏览器
    c = visitor(app)
    assert c.post("/login", json={"key": key}).json() == {"ok": True}
    return c


def events(dbp, *actions) -> list[dict]:
    with nx._read(dbp) as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM events ORDER BY id") if not actions or r["action"] in actions]


def operations(app) -> set[str]:
    """看板上所有会改变状态的接口。/{action} 这种一条路由管几个操作的，从「只支持 …」的报错里取出全部操作名。"""
    found, c = set(), board(app)
    for route in all_routes(app.routes):
        methods = getattr(route, "methods", None)
        if route.path in auth.OPEN:
            continue
        if methods is None:
            assert route.path == "/p/{name}/{path:path}", route.path  # 不限方法的只有总入口的转发，由子看板判断
            continue
        for method in methods - {"GET", "HEAD"}:
            path = re.sub(r"\{(?!action\})[^}]+\}", "*", route.path)
            if "{action}" not in path:
                found.add(f"{method}:{path}")
                continue
            error = c.request(method, path.replace("*", "1").replace("{action}", "no-such-action")).json()["error"]
            found |= {f"{method}:{path.replace('{action}', name)}" for name in re.search("只支持 (.+)。", error)[1].split(" / ")}
    return found


class Recorder:
    """放在 Gate 里面：打开以后只记下到达的请求，不真的执行。"""

    def __init__(self, app, box):
        self.app, self.box = app, box

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not self.box["on"]:
            return await self.app(scope, receive, send)
        self.box["seen"].append(f"{scope['method']}:{scope['path']}")
        await JSONResponse({"reached": True})(scope, receive, send)


# ---------- 归类和授权 ----------

def test_every_changing_route_is_classified(app):
    found = operations(app)
    assert found == set(KINDS), "新接口要在 auth.TABLE 和这里归类；去掉的接口要从两处删掉"
    entries = [e for text in auth.TABLE.values() for e in text.split()]
    assert len(entries) == len(set(entries)) == len(KINDS)  # 表里没有重复的，也没有多余的
    assert {e: auth.rule(*e.replace("*", "1").split(":")) for e in found} == KINDS
    assert set(auth.GRANTS) == set(EXPECT) - {"allow", "owner"} | {"accept"}


def test_unclassified_route_is_found_and_refused(app):
    app.post("/api/added-later")(lambda: {"ok": True})
    app.delete("/api/tasks/{task_id}")(lambda task_id: {"ok": True})  # 同一路径换个方法也要另外归类
    c = bearer(app, make_key(app, "Jarvis", *auth.GRANTS)[1])
    assert operations(app) - set(KINDS) == {"POST:/api/added-later", "DELETE:/api/tasks/*"}
    for method, path in (("POST", "/api/added-later"), ("DELETE", "/api/tasks/1"), ("POST", "/api/tasks/"), ("PUT", "/api/tasks"), ("POST", "/no-such")):
        assert c.request(method, path).status_code == 403, (method, path)
    assert board(app).post("/api/added-later").status_code == 200


@pytest.mark.parametrize("login", [True, False], ids=["browser", "bearer"])
def test_each_operation_allowed_denied_and_allowed_after_grant(app, dbp, login):
    box = {"on": False, "seen": []}
    app.user_middleware.append(Middleware(Recorder, box=box))
    key_id, key = make_key(app)
    c, owner = browser(app, key) if login else bearer(app, key), board(app)
    box["on"] = True

    def reaches(client, entry) -> bool:
        box["seen"].clear()
        method, path = entry.replace("*", "1").split(":")
        r = client.request(method, path)
        assert box["seen"] == ([f"{method}:{path}"] if r.status_code == 200 else []), entry
        if r.status_code != 200:
            kind = KINDS[entry]
            why = f"「{auth.GRANTS[kind]}」需要本人授权，请让本人在设置页给「Jarvis」打开" if kind in auth.GRANTS else "这个操作只有本人能做"
            assert r.status_code == 403 and r.json() == {"error": f"{why}。什么都没做。"}, entry
        return r.status_code == 200

    def allowed() -> set[str]:
        return {e for e in KINDS if reaches(c, e)}

    free = {e for e, kind in KINDS.items() if kind == "allow"}
    assert all(reaches(owner, e) for e in KINDS)
    assert allowed() == free  # 默认全关
    for grant in auth.GRANTS:
        app.state.auth.change_key(key_id, grant, True)
        assert allowed() == free | {e for e, kind in KINDS.items() if kind == grant}, grant  # 只多出这一项
        app.state.auth.change_key(key_id, grant, False)
    assert allowed() == free
    for grant in auth.GRANTS:
        app.state.auth.change_key(key_id, grant, True)
    assert allowed() == {e for e, kind in KINDS.items() if kind != "owner"}
    for path in ("/", "/chat", "/api/state", "/api/auto/state", "/api/push/status", "/api/security/overview", "/api/auth/keys"):
        assert c.get(path).status_code == 200, path  # 查看都允许


def test_key_cannot_manage_keys_or_grants(app, dbp):
    mine, key = make_key(app, "Jarvis", *auth.GRANTS)
    other, _ = make_key(app, "别的程序")
    before, seen = app.state.auth.keys(), len(events(dbp))
    for c in (bearer(app, key), browser(app, key), board(app)):
        c.headers["Authorization"] = f"Bearer {key}"  # 最后一个另外带着本人的 Cookie：有 Bearer 就只认它
        for target in (mine, other):
            for path, body in ((f"/api/auth/keys/{target}/grant", {"grant": "push", "on": True}), (f"/api/auth/keys/{target}/grant", {"grant": "push", "on": False}),
                               (f"/api/auth/keys/{target}/revoke", None), ("/api/auth/keys", {"name": "新的"}), ("/api/auth/logout", None)):
                r = c.post(path, json=body)
                assert r.status_code == 403 and "只有本人能做" in r.json()["error"], path
    assert app.state.auth.keys() == before and len(events(dbp)) == seen


def test_owner_manages_keys_through_the_api(app, dbp):
    c = board(app)
    made = c.post("/api/auth/keys", json={"name": "  Jarvis   助手 "})
    assert made.headers["cache-control"] == "no-store" and set(made.json()) == {"id", "name", "key"} and made.json()["name"] == "Jarvis 助手"
    path = f"/api/auth/keys/{made.json()['id']}"
    [listed] = c.get("/api/auth/keys").json()["keys"]
    assert listed["grants"] == [] and set(listed) == {"id", "name", "grants", "created"}
    assert c.post(path + "/grant", json={"grant": "push", "on": True}).json()["keys"][0]["grants"] == ["push"]
    for body in ({}, {"grant": None, "on": True}, {"grant": "owner", "on": True}, {"grant": "allow", "on": True}, {"grant": "push project", "on": True},
                 {"grant": "push", "on": 1}, {"grant": "push", "on": "false"}, {"grant": "push"}):  # 写错的不会改授权，也不会误当成作废
        assert c.post(path + "/grant", json=body).status_code == 400, body
    assert c.get("/api/auth/keys").json()["keys"][0]["grants"] == ["push"]
    for name in ("jarvis 助手", "", "  ", None, 1, ["x"], "长" * 21, "a\u200bb", "a\x00b"):  # 重复（不分大小写）、空的、太长、看不见的字符
        assert c.post("/api/auth/keys", json={"name": name}).status_code == 400, name
    assert c.post(path + "/revoke").json()["keys"] == []
    assert c.post(path + "/revoke").status_code == c.post(path + "/grant", json={"grant": "push", "on": True}).status_code == 400
    assert c.post("/api/auth/keys", json={"name": "Jarvis 助手"}).status_code == 400  # 作废的名字也不能再用
    assert [(e["action"], e["detail"], e["actor"], e["via"]) for e in events(dbp)] == [
        ("key_create", "生成专用密钥「Jarvis 助手」", "human", None), ("key_grant", "打开「Jarvis 助手」的授权：推送", "human", None),
        ("key_revoke", "作废专用密钥「Jarvis 助手」", "human", None)]
    assert [e["type"] for e in c.get("/api/security/overview").json()["events"]] == ["key_revoke", "key_grant", "key_create"]


def test_nothing_changes_when_the_record_cannot_be_written(nexus_data, repo):
    broken = []

    def record(action, detail):
        if broken:
            raise nx.NexusError("任务库写不了")

    a = auth.Auth(nexus_data, repo, record)
    made = a.create_key("Jarvis")
    broken.append(1)
    before = a.keys()
    for change in (lambda: a.create_key("另一个"), lambda: a.change_key(made["id"], "push", True), lambda: a.change_key(made["id"])):
        with pytest.raises(nx.NexusError, match="任务库写不了"):
            change()
    assert a.keys() == before and a.who("", made["key"]).name == "Jarvis"


# ---------- 登录、作废和关掉授权 ----------

def test_bearer_needs_no_origin_but_wrong_origin_is_refused(app):
    _, key = make_key(app)
    body = {"title": "t", "spec": "s"}
    assert bearer(app, key).post("/api/tasks", json=body).status_code == 200
    assert bearer(app, key, Origin=BASE).post("/api/tasks", json=body).status_code == 200
    for origin in ("", "null", "http://evil.example", "http://127.0.0.1:9999"):
        r = bearer(app, key, Origin=origin).post("/api/tasks", json=body)
        assert r.status_code == 403 and "Origin" in r.json()["error"], origin
    assert bearer(app, key, Host="evil.example:8765").get("/api/state").status_code == 403
    cookie_only = browser(app, key)
    del cookie_only.headers["Origin"]
    for value in (None, "Basic eDp5", key):  # 没有 Bearer 的照旧要求 Origin
        assert cookie_only.post("/api/tasks", json=body, headers={"Authorization": value} if value else {}).status_code == 403, value
    assert len(board(app).get("/api/state").json()["tasks"]) == 2


def test_invalid_bearer_never_falls_back_to_the_cookie(app, nexus_data):
    c = board(app)
    for wrong in ("", "x", "nxk_" + "0" * 43, auth.owner_key(nexus_data)):  # 本人密钥只用来签登录码，不能当专用密钥用
        r = c.get("/api/state", headers={"Authorization": f"Bearer {wrong}"})
        assert r.status_code == 401 and r.json() == {"error": auth.BAD_KEY}, wrong
    for wrong in ("", "x", None, 1, [], auth.owner_key(nexus_data)):
        r = visitor(app).post("/login", json={"key": wrong})
        assert r.status_code == 401 and r.json() == {"error": auth.BAD_KEY} and "set-cookie" not in r.headers, wrong


def test_revoke_ends_requests_and_browser_logins_at_once(app):
    key_id, key = make_key(app, "Jarvis", "push")
    other = bearer(app, make_key(app, "别的程序")[1])
    api, page, owner = bearer(app, key), browser(app, key), board(app)
    assert api.get("/api/state").json()["me"] == page.get("/api/state").json()["me"] == page.get("/api/chat/state").json()["me"] == {"name": "Jarvis", "grants": ["push"]}
    assert owner.get("/api/state").json()["me"] is None is owner.get("/api/chat/state").json()["me"]
    assert owner.post(f"/api/auth/keys/{key_id}/revoke").status_code == 200
    assert api.get("/api/state").json() == {"error": auth.BAD_KEY} and page.get("/api/state").json() == {"error": auth.EXPIRED}
    for c in (api, page):
        assert c.get("/api/state").status_code == c.post("/api/tasks", json={"title": "t", "spec": "s"}).status_code == 401
    assert visitor(app).post("/login", json={"key": key}).status_code == 401
    assert owner.get("/api/state").json()["tasks"] == [] and other.get("/api/state").status_code == 200  # 别的登录和密钥不受影响


def test_turning_a_grant_off_takes_effect_at_once(app, dbp):
    key_id, key = make_key(app)
    api, page, owner = bearer(app, key), browser(app, key), board(app)
    limit = {"limited_until": "2099-01-01T00:00:00+00:00", "memo": ""}

    def switch(on):
        assert owner.post(f"/api/auth/keys/{key_id}/grant", json={"grant": "limits", "on": on}).status_code == 200

    for on in (False, True, False):
        switch(on)
        for c in (api, page):
            assert c.post("/api/agents/codex", json=limit).status_code == (200 if on else 403)
            assert c.get("/api/state").json()["me"]["grants"] == ["limits"] * on
    assert [(e["actor"], e["via"]) for e in events(dbp, "agent_limit")] == [("human", "Jarvis")] * 2 and not events(dbp, "key_use")
    assert [e["detail"] for e in events(dbp, "key_grant")] == ["打开「Jarvis」的授权：改额度和限流", "关闭「Jarvis」的授权：改额度和限流"]


def test_key_login_expires_and_logout_all_keeps_the_key(app, nexus_data):
    _, key = make_key(app)
    page = browser(app, key)

    def idle(days):
        with closing(sqlite3.connect(nexus_data / "auth" / "auth.db")) as conn, conn:
            conn.execute("UPDATE key_sessions SET seen=?", (time.time() - days * 86400,))

    idle(29)
    r = page.get("/api/state")
    assert r.status_code == 200 and "Max-Age" in r.headers["set-cookie"] and "set-cookie" not in page.get("/api/state").headers
    idle(31)
    assert page.get("/api/state").status_code == 401
    page = browser(app, key)
    assert board(app).post("/api/auth/logout").status_code == 200
    assert page.get("/api/state").status_code == 401 and bearer(app, key).get("/api/state").status_code == 200


# ---------- 推送、同步 ----------

def test_granted_push_only_reaches_private_repositories(app, repo, monkeypatch):
    br = git(repo, "symbolic-ref", "--short", "HEAD").strip()
    git(repo, "remote", "add", "origin", "https://github.com/someone/demo.git")
    git(repo, "update-ref", f"refs/remotes/origin/{br}", "HEAD")
    git(repo, "config", f"branch.{br}.remote", "origin")
    git(repo, "config", f"branch.{br}.merge", f"refs/heads/{br}")
    (repo / "new.txt").write_text("x\n", encoding="utf-8")
    git(repo, "add", "new.txt")
    git(repo, "commit", "-q", "--no-verify", "-m", "new")
    answer, pushed, real = [], [], subprocess.run

    def run(argv, **kw):  # 不联网：gh 的回答用 answer，git push 只记下来
        if argv[0] == "fake-gh":
            return subprocess.CompletedProcess(argv, *answer)
        if "push" in argv[1:] and "--porcelain" in argv:
            pushed.append(argv)
            return subprocess.CompletedProcess(argv, 0, b"", b"")
        return real(argv, **kw)

    monkeypatch.setattr(push.agents, "locate", lambda name, untrusted=(): ("fake-gh", None))
    monkeypatch.setattr(push.subprocess, "run", run)
    key_id, key = make_key(app)
    api = bearer(app, key)

    def attempt(c, public_ok=True):
        return c.post("/api/push", json={"confirmed": True, "public_ok": public_ok, "target": c.get("/api/push/preview").json()["target"]})

    answer[:] = 0, b"true\n", b""
    assert attempt(api).status_code == 403 and not pushed  # 私有，但没有授权
    app.state.auth.change_key(key_id, "push", True)
    for answer[:] in ((0, b"false\n", b""), (1, b"", b"HTTP 404"), (0, b"", b"")):  # 公开的、查不到的
        for public_ok in (True, False):
            r = attempt(api, public_ok)
            assert r.status_code == 403 and "「Jarvis」只能推送到确认是私有的仓库，要由本人来推" in r.json()["error"], answer
    listed = board(app).get("/api/state").json()["asks"]  # 本人能推的，记进「等你确认」（T-136）
    assert [(a["name"], a["missing"]) for a in listed] == [("推送", "仓库没有确认是私有的")]
    assert api.post("/api/push", json={}).status_code == 400  # 还差别的（没有勾选确认）：照旧只说明原因
    monkeypatch.setattr(push.agents, "locate", lambda name, untrusted=(): (None, None))  # 没装 gh
    assert "要由本人来推" in attempt(api).json()["error"] and not pushed
    monkeypatch.setattr(push.agents, "locate", lambda name, untrusted=(): ("fake-gh", None))
    answer[:] = 0, b"true\n", b""
    r = attempt(api, False)
    assert r.status_code == 200 and len(pushed) == 1, r.text
    answer[:] = 0, b"false\n", b""
    assert attempt(board(app)).status_code == 200 and len(pushed) == 2  # 本人照旧可以勾选后推送


def test_push_by_key_is_recorded_only_when_it_worked(app, dbp, monkeypatch):
    _, key = make_key(app, "Jarvis", "push")
    results = [nx.NexusError("没有推送成"), {"pushed": 1}]

    def fake(*args):
        if isinstance(r := results.pop(0), Exception):
            raise r
        return r

    monkeypatch.setattr(push, "push", fake)
    api = bearer(app, key)
    assert [api.post("/api/push", json={}).status_code for _ in range(2)] == [400, 200]
    assert [(e["detail"], e["actor"], e["via"]) for e in events(dbp, "key_use")] == [("推送", "human", "Jarvis")]
    assert board(app).get("/api/security/overview").json()["events"][0]["via"] == "Jarvis"


def test_sync_that_needs_a_person_is_refused(app, dbp, monkeypatch):
    calls = []
    monkeypatch.setattr("nexus.web.sync.request", lambda *args: calls.append(args[2:]) or {"ok": True})
    api, owner = bearer(app, make_key(app, "Jarvis", *auth.GRANTS)[1]), board(app)
    nx.create_task(dbp, "任务", "规格")
    for extra in ({"choice": "x"}, {"choice": ""}, {"tests_confirmed": True}, {"choice": "x", "tests_confirmed": True}):
        r = api.post("/api/tasks/T-001/sync", json={"message": "m", **extra})
        assert r.status_code == 403 and "要由本人" in r.json()["error"] and not calls, extra
    assert api.post("/api/tasks/T-001/sync", json={"message": "m"}).status_code == 200 and len(calls) == 1
    assert owner.post("/api/tasks/T-001/sync", json={"message": "m", "choice": "x", "tests_confirmed": True}).status_code == 200 and len(calls) == 2


# ---------- 记录 ----------

def test_history_tells_who_did_it_and_actor_stays_human(app, dbp):
    _, key = make_key(app)
    api, page, owner = bearer(app, key), browser(app, key), board(app)
    assert page.post("/api/tasks", json={"title": "t", "spec": "s"}).json()["key"] == "T-001"
    assert api.post("/api/tasks/T-001/block", json={"reason": "等一下"}).status_code == 200
    assert owner.post("/api/tasks/T-001/unblock").status_code == 200
    want = [("create", "human", "Jarvis"), ("block", "human", "Jarvis"), ("unblock", "human", None)]
    assert [(e["action"], e["actor"], e["via"]) for e in owner.get("/api/tasks/T-001").json()["events"]] == want
    assert [(e["action"], e["actor"], e["via"]) for e in owner.get("/api/trails").json()["T-001"]] == want


def test_only_human_events_carry_the_name(dbp):
    token = nx.VIA.set(nx.Who(1, "Jarvis", ()))
    try:
        with nx._tx(dbp) as conn:
            for actor in ("human", "claude", "nexus"):
                nx._event(conn, None, actor, "x")
    finally:
        nx.VIA.reset(token)
    assert [e["via"] for e in events(dbp)] == ["Jarvis", None, None]


def test_old_database_is_upgraded_without_changing_data(tmp_path):
    path, old = tmp_path / "old.db", nx.SCHEMA.replace(", created_at TEXT NOT NULL, via TEXT\n", ", created_at TEXT NOT NULL\n")
    assert old != nx.SCHEMA

    def dump():
        with closing(sqlite3.connect(path)) as conn:
            tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
            return {t: conn.execute(f"SELECT * FROM {t}").fetchall() for t in tables}

    with closing(sqlite3.connect(path)) as conn, conn:
        conn.executescript(old)
        conn.execute("INSERT INTO agents(name, memo) VALUES ('codex', '备注')")
        conn.executemany("INSERT INTO events(task_id, actor, action, detail, created_at) VALUES (?,?,?,?,?)",
                         [(1, "human", "create", "旧的", "2026-01-01T00:00:00+00:00"), (None, "human", "agent_limit", None, "2026-01-02T00:00:00+00:00")])
    before = dump()
    nx.init_db(path)
    nx.init_db(path)  # 再次打开不报错
    after = dump()
    assert after.pop("events") == [(*row, None) for row in before.pop("events")] and after == before
    nx.create_task(path, "新任务", "规格")
    assert events(path)[-1]["via"] is None


def test_chat_message_shows_the_key_and_tells_the_models(app):
    _, key = make_key(app)
    assert bearer(app, key).post("/api/chat/messages", json={"text": "请看一下进度"}).status_code == 200
    owner = board(app)
    assert owner.post("/api/chat/messages", json={"text": "我自己说的"}).status_code == 200
    first, second = owner.get("/api/chat/state").json()["messages"]
    assert (first["from"], first["via"]) == ("me", "Jarvis") and second["from"] == "me" and "via" not in second
    run = app.state.chat.get("main")
    for trigger in (first, second):
        prompt = run._prompt(run.cfg.members["claude"], trigger["id"], {"upto": 0, "text": ""})
        history, _, ask = prompt.partition("## 需要你回复的消息")
        assert f"[#{first['id']} Jarvis（代「我」发送的程序，不是本人） " in (ask if trigger is first else history)
        assert f"[#{second['id']} 我 " in (ask if trigger is second else history)


def test_project_created_by_a_key_is_audited_with_its_name(tmp_path, nexus_data, fake_init):  # noqa: F811
    write_root(nexus_data, tmp_path)
    token = nx.VIA.set(nx.Who(1, "Jarvis", ("project",)))
    try:
        projects.create_project(nexus_data, "codex", "demo", str(tmp_path / "app"), "default")
    finally:
        nx.VIA.reset(token)
    entry = json.loads((nexus_data / "project-audit.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert (entry["approver"], entry["via"]) == ("human", "Jarvis")


# ---------- 密钥只出现一次 ----------

def test_key_is_shown_only_once(app, dbp, repo, nexus_data, capfd, caplog):
    owner = board(app)
    made = owner.post("/api/auth/keys", json={"name": "Jarvis"}).json()
    key = made["key"]
    assert auth.KEY.fullmatch(key)
    page, api, path = browser(app, key), bearer(app, key), f"/api/auth/keys/{made['id']}"
    replies = [owner.post(path + "/grant", json={"grant": "push", "on": True}), page.post("/api/tasks", json={"title": "t", "spec": "s"}),
               api.post("/api/auth/keys", json={"name": "x"}), api.post("/api/push", json={}), api.post("/api/chat/messages", json={"text": "你好"}),
               owner.post("/api/auth/keys", json={"name": key}), owner.post(path + "/grant", json={"grant": key, "on": True}),
               visitor(app).post("/login", json={"key": key + "0"}), visitor(app).post("/login", content=json.dumps({"key": [key]}))]
    for c in (owner, page, api):
        replies += [c.get(p) for p in ("/", "/chat", "/login", "/api/auth/keys", "/api/state", "/api/trails", "/api/security/overview", "/api/chat/state", "/api/tasks/T-001")]
    replies += [owner.post(path + "/revoke"), owner.get("/api/auth/keys")]
    assert not [str(r.request.url) for r in replies if key in r.text or key in str(r.headers)]
    files = [p for folder in (nexus_data, dbp.parent, repo) for p in folder.rglob("*") if p.is_file()]
    assert nexus_data / "auth" / "auth.db" in files and not [p for p in files if key.encode() in p.read_bytes()]  # 只存哈希
    printed = capfd.readouterr()
    assert key not in printed.out + printed.err + caplog.text
    for text in (f"密钥 {key} 结束", f"Authorization: Bearer {key}"):  # 万一出现在报错里，launch.py 写日志前也会去掉
        assert key[4:] not in launch.cleaner()(text.encode()).decode()


# ---------- 总入口和子看板：真实服务器 ----------

def ask(port, path, key, method="GET", body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    conn.request(method, path, body and json.dumps(body), {"Authorization": f"Bearer {key}", "Content-Type": "application/json"})
    return conn.getresponse()


def test_child_board_checks_the_key_through_the_hub_and_streams_end_on_revoke(repo, dbp, tmp_path, monkeypatch):
    monkeypatch.setattr(auth, "STREAM_SEC", 0)
    other, other_db = init_repo(tmp_path / "alpha"), tmp_path / "alpha.db"
    nx.init_db(other_db)
    with serving(other, other_db) as (_, child_port):
        monkeypatch.setattr(routes, "HOME", repo)
        with serving(repo, dbp) as (main, port):
            alpha = hub.Child("alpha", other, "running")
            alpha.port = child_port
            main.state.hub.children = [alpha]
            key_id, key = make_key(main)  # 在总入口生成，子看板也认
            assert ask(port, "/p/alpha/api/tasks", key, "POST", {"title": "t", "spec": "s"}).status == 200
            assert [(e["actor"], e["via"]) for e in events(other_db)] == [("human", "Jarvis")]
            for path in ("/api/auto/parallel", "/api/tasks/T-001/done", "/api/auth/keys", "/api/auth/logout"):
                assert ask(port, "/p/alpha" + path, key, "POST", {"on": True}).status == ask(child_port, path, key, "POST", {"on": True}).status == 403, path
            assert [a["name"] for a in asks.listing(other_db)] == ["改并行开关", "完成", "管理专用密钥", "退出所有登录"] and asks.listing(dbp) == []  # 记在子项目自己那里
            assert ask(port, "/p/alpha/api/state", "nxk_" + "0" * 43).status == 401
            streams = [ask(port, "/p/alpha/api/stream", key), ask(child_port, "/api/stream", key)]
            for s in streams:
                assert s.status == 200 and s.readline() == b"retry: 2000\n" and s.readline() == b"data: hello\n"
            main.state.auth.change_key(key_id)
            nx.create_task(other_db, "变化", "规格")
            for s in streams:
                assert s.read().strip() == b""
            assert ask(port, "/p/alpha/api/state", key).status == ask(child_port, "/api/state", key).status == 401


def test_line_budget():
    """CONFIRMED.md「用 API 接入模型」：auth.py 300 → 310。"""
    with open(auth.__file__, encoding="utf-8") as f:
        assert len(f.readlines()) <= 310
