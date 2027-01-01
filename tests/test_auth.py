"""看板登录（T-134，nexus/auth.py）：所有路由都要登录、登录码、登录状态、退出所有登录、总入口和子看板、跨站请求、日志。"""

import http.client
import json
import os
import re
import socket
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from pathlib import Path

import pytest
import uvicorn
from fastapi import WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from nexus import auth, config, hub, web
from nexus import db as nx
from nexus.chat import routes
from tests.conftest import board, cookie, init_repo, together
from tests.test_chat_images import PNG
from tests.test_hub import until

BASE = "http://127.0.0.1:8765"
BROWSER = {"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}


def make(project, dbp, port=8765):
    return web.create_app(config.Config(project=project, db=dbp, agent=None, stale_min=45, web_port=port))


@pytest.fixture
def app(repo, dbp, monkeypatch):
    """安装目录的看板（总入口）：普通看板有的路由它都有，另外有 /api/hub 和 /p/。"""
    monkeypatch.setattr(routes, "HOME", repo)
    app = make(repo, dbp)
    yield app
    app.state.auto.close()
    app.state.chat.shutdown()


def visitor(app, **headers) -> TestClient:  # 没登录的浏览器
    return TestClient(app, base_url=BASE, headers={"Origin": BASE, **headers})


def code_of(data) -> str:
    return auth.link(data, 8765).partition("#")[2]


def all_routes(routes_):  # 展开 include_router 套着的
    for r in routes_:
        inner = getattr(r, "routes", None) or getattr(getattr(r, "original_router", None), "routes", None)
        if inner:
            yield from all_routes(inner)
        else:
            yield r


# ---------- 所有路由 ----------

def test_every_route_needs_login(app):
    reached = []
    app.get("/api/added-later")(lambda: reached.append("api"))  # 以后新加的路由不用另外登记
    app.router.add_route("/raw-later", lambda request: reached.append("raw"))
    seen, c = set(), visitor(app)
    for route in all_routes(app.routes):
        path = re.sub(r"\{[^}]+\}", "x", route.path)
        for method in sorted(getattr(route, "methods", None) or {"GET", "POST", "DELETE", "PROPFIND"}):
            seen.add(route.path)
            r = c.request(method, path)
            if path in ("/login", "/api/ping"):
                assert r.status_code in (200, 401) and ("登录链接无效" in r.text if r.status_code == 401 else True), (method, path)
                continue
            assert r.status_code == 401, (method, path)
            assert method == "HEAD" or r.json() == {"error": auth.EXPIRED}, (method, path)
    assert not reached
    assert {"/", "/v5", "/chat", "/login", "/api/ping", "/api/state", "/api/stream", "/api/tasks/{task_id}/{action}", "/api/push", "/api/auto/state",
            "/api/auto/logs/{task}/{name}", "/api/chat/state", "/api/chat/stream", "/api/chat/files/{mid}/{name}", "/api/hub/projects",
            "/api/hub/stop", "/p/{name}", "/p/{name}/{path:path}", "/api/auth/logout", "/api/added-later", "/raw-later"} <= seen
    assert auth.OPEN == {"/login", "/api/ping"}
    for path in ("/login/", "/login/x", "/api/ping/", "/p/x/login", "/p/x/api/ping", "/LOGIN", "/no-such-page", "//login"):
        assert c.get(path, follow_redirects=False).status_code == 401, path


def test_websocket_routes_are_refused(app):
    @app.websocket("/ws")
    async def ws(sock: WebSocket):
        await sock.accept()

    with pytest.raises(WebSocketDisconnect), visitor(app).websocket_connect("/ws"):
        pass


def test_browser_sees_login_page_and_ping_tells_only_the_project_hash(app, repo):
    c = visitor(app)
    for path in ("/", "/chat", "/p/x/"):
        r = c.get(path, headers=BROWSER)
        assert r.status_code == 401 and "<h1>登录 RelayTern 接力燕鸥</h1>" in r.text and r.headers["cache-control"] == "no-store", path
    r = c.get("/login")
    assert r.status_code == 200 and "双击 RelayTern 安装目录里的 start-nexus.bat" in r.text and "set-cookie" not in r.headers
    assert c.get("/api/ping").json() == {"nexus": True, "project": auth.project_id(repo)}
    assert str(repo) not in c.get("/api/ping").text and re.fullmatch("[0-9a-f]{64}", auth.project_id(repo))


def test_login_page_brings_its_own_english(app, nexus_data, tmp_path, monkeypatch):
    """界面文字的英文（T-150）：/en.json 要登录才能读，登录页用得到的那几条由后台写进页面；读不到时照样能登录，显示中文。"""
    def words(page: str) -> dict:
        return json.loads(re.search(r"^const EN = (\{.*\});", page, re.M)[1])

    c = visitor(app)
    assert c.get("/en.json").status_code == 401
    table = json.loads(auth.PAGE.with_name("en.json").read_text(encoding="utf-8"))
    sent = words(c.get("/login").text)
    assert sent["登录 RelayTern 接力燕鸥"] == "Sign in to RelayTern" and sent.items() <= table.items() and len(sent) < 40
    page = tmp_path / "login.html"
    page.write_text(auth.PAGE.read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(auth, "PAGE", page)
    for bad in (None, "{", '{"登录": "</script><b>"}'):
        if bad:
            page.with_name("en.json").write_text(bad, encoding="utf-8")
        r = c.get("/login")
        assert r.status_code == 200 and "<h1>登录 RelayTern 接力燕鸥</h1>" in r.text and "</script><b>" not in r.text
        assert words(r.text) == ({"登录": "</script><b>"} if bad and "b>" in bad else {})
    assert c.post("/login", json={"code": code_of(nexus_data)}).status_code == 200
    assert c.get("/en.json").json() == table

# ---------- 登录码和登录状态 ----------

def test_login_sets_strict_cookie_and_code_works_once(app, nexus_data):
    c, code = visitor(app), code_of(nexus_data)
    r = c.post("/login", json={"code": code})
    assert r.status_code == 200 and r.json() == {"ok": True}
    name, _, rest = r.headers["set-cookie"].partition("=")
    token, *flags = rest.split("; ")
    assert name == app.state.auth.cookie and set(flags) == {"HttpOnly", "SameSite=Strict", "Path=/", f"Max-Age={30 * 86400}"}
    assert c.get("/api/state").status_code == 200 and c.get("/").status_code == 200
    other = visitor(app)
    again = other.post("/login", json={"code": code})  # 用过一次就作废
    assert again.status_code == 401 and "set-cookie" not in again.headers and code not in again.text
    assert other.get("/api/state").status_code == 401
    stored = b"".join(p.read_bytes() for p in (nexus_data / "auth").iterdir() if p.name != "owner.key")
    for private in (token, code, auth.owner_key(nexus_data)):  # auth/ 里只有哈希，唯一的例外是 owner.key
        assert private.encode() not in stored
    assert sorted(p.name for p in (nexus_data / "auth").iterdir()) == ["auth.db", "owner.key"]


def test_wrong_codes_are_refused(app, nexus_data, tmp_path):
    c, good = visitor(app), code_of(nexus_data)
    head, sign = good.rsplit(".", 1)
    later = re.sub(r"nxc_\d+", lambda m: f"nxc_{int(m[0][4:]) + 1}", good)  # 改了签发时间，签名对不上
    for bad in ("", "x", good[:-1], good + "0", head + "." + "0" * 64, later, code_of(tmp_path / "other"), good.upper(), None, 1, [good], {"code": good}):
        r = c.post("/login", json={"code": bad})
        assert r.status_code == 401 and r.json() == {"error": auth.BAD_CODE} and "set-cookie" not in r.headers, bad
        assert json.loads(r.headers["x-english"]).startswith("The sign-in link is not valid")  # 登录页读不到 en.json，英文放在回应头里（T-152）
    for body in (b"", b"{", b"\xff\xfe", b"[]", b'"x"', json.dumps({"code": good, "pad": "x" * 2000}).encode()):
        r = c.post("/login", content=body)
        assert r.status_code == 401 and good not in r.text, body[:20]
    assert c.get("/login", params={"code": good}).status_code == 200 and c.get("/api/state").status_code == 401  # GET 不能登录
    assert c.post("/login", json={"code": good}).status_code == 200  # 上面写错的都没有用掉它


def test_code_expires_after_60_seconds(nexus_data, repo, monkeypatch):
    a, real, shift = auth.Auth(nexus_data, repo), time.time_ns, [0]
    monkeypatch.setattr(auth.time, "time_ns", lambda: real() + shift[0] * 10**9)
    codes = [code_of(nexus_data) for _ in range(3)]
    shift[0] = 55
    assert a.redeem(codes[0])
    shift[0] = 61
    assert a.redeem(codes[1]) is None
    shift[0] = -5  # 系统时间调回去了：签发时间比现在还晚
    assert a.redeem(codes[2]) is None


def test_same_code_at_the_same_time_only_one_wins(nexus_data, repo):
    boards, code = [auth.Auth(nexus_data, repo) for _ in range(6)], code_of(nexus_data)
    assert len([t for t in together(*(lambda a=a: a.redeem(code) for a in boards)) if t]) == 1


def test_login_survives_restart_and_expires_after_30_idle_days(repo, dbp, nexus_data):
    def seen(days):
        with closing(sqlite3.connect(nexus_data / "auth" / "auth.db")) as conn, conn:
            conn.execute("UPDATE sessions SET seen=?", (time.time() - days * 86400,))

    first = make(repo, dbp)
    with board(first) as c:
        header = c.headers["Cookie"]
        assert c.get("/api/state").status_code == 200
    first.state.auto.close()
    again = make(repo, dbp)  # 看板重启
    c = visitor(again, Cookie=header)
    r = c.get("/api/state")
    assert r.status_code == 200 and "set-cookie" not in r.headers  # 刚用过：不用每次都更新
    seen(29)
    r = c.get("/api/state")
    assert r.status_code == 200 and r.headers["set-cookie"] == again.state.auth.set_cookie(header.partition("=")[2])  # 用了就重新算 30 天
    assert "set-cookie" not in c.get("/api/state").headers
    seen(31)
    assert visitor(again, Cookie=header).get("/api/state").status_code == 401
    again.state.auto.close()


def test_logout_all_ends_every_login_and_unused_code(app, nexus_data):
    one, two, unused = board(app), board(app), code_of(nexus_data)
    assert one.get("/api/state").status_code == two.get("/api/state").status_code == 200
    assert visitor(app).post("/api/auth/logout").status_code == 401 and one.get("/api/state").status_code == 200
    assert one.post("/api/auth/logout").json() == {"ok": True}
    for c in (one, two):
        assert c.get("/api/state").status_code == 401 and c.get("/", headers=BROWSER).status_code == 401
    assert visitor(app).post("/login", json={"code": unused}).status_code == 401
    time.sleep(0.05)  # 系统时钟的最小刻度约 16 毫秒：同一刻度里签发的也算退出之前的
    assert board(app).get("/api/state").status_code == 200  # 重新打开就能再登录


def test_unreadable_login_data_means_no_access(app, nexus_data):
    c = board(app)
    (nexus_data / "auth" / "auth.db").write_bytes(b"broken" * 1000)
    r = c.get("/api/state")
    assert r.status_code == 503 and "auth/auth.db" in r.json()["error"] and c.headers["Cookie"].partition("=")[2] not in r.text
    (nexus_data / "auth" / "auth.db").unlink()
    assert c.get("/api/state").status_code == 401
    assert visitor(app).post("/login", json={"code": code_of(nexus_data)}).status_code == 200


@pytest.mark.skipif(os.name != "nt", reason="并发创建 owner.key 依赖 Windows 的改名行为：目标文件已存在时不覆盖")
def test_owner_key_is_created_once_and_never_shown(tmp_path):
    keys = together(*[lambda: auth.owner_key(tmp_path)] * 8)
    assert len(set(keys)) == 1 and [p.name for p in (tmp_path / "auth").iterdir()] == ["owner.key"]
    assert auth.owner_key(tmp_path) == keys[0] != auth.owner_key(tmp_path / "other")
    for broken in ("", "nxk_short", "不是密钥"):
        (tmp_path / "auth" / "owner.key").write_text(broken, encoding="utf-8")
        with pytest.raises(nx.NexusError, match="owner.key") as e:
            auth.owner_key(tmp_path)
        assert not broken or broken not in str(e.value)


def test_owner_key_waits_while_another_board_is_still_creating_it(tmp_path, monkeypatch):
    """Windows 上别的看板刚改好名、还没放手时，读 owner.key 会短暂被拒绝：等一下再读；一直读不了才报错。"""
    key, read, refused = auth.owner_key(tmp_path), Path.read_text, []

    def busy(path, *args, **kwargs):
        if path.name == "owner.key" and len(refused) < times:
            refused.append(path)
            raise PermissionError(13, "Permission denied")
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", busy)
    times = 3
    assert auth.owner_key(tmp_path) == key and len(refused) == 3
    times = 1000
    with pytest.raises(nx.NexusError, match="PermissionError"):
        auth.owner_key(tmp_path)
    assert len(refused) == 3 + 21


# ---------- 跨站请求 ----------

def test_cross_site_requests_are_still_refused(app, dbp, nexus_data):
    c, evil = board(app), "http://evil.example"
    for origin in ("", "null", evil, "http://127.0.0.1:9999"):  # 浏览器带上了有效的 Cookie 也不行
        for path in ("/api/tasks", "/api/auth/logout", "/api/push"):
            r = c.post(path, json={"title": "t", "spec": "s"}, headers={"Origin": origin})
            assert r.status_code == 403 and "Origin" in r.json()["error"], (origin, path)
    code = code_of(nexus_data)
    assert visitor(app, Origin=evil).post("/login", json={"code": code}).status_code == 403
    for path in ("/", "/api/state", "/login", "/api/ping"):  # DNS 重绑定
        assert c.get(path, headers={"Host": "evil.example:8765"}).status_code == 403, path
    assert c.get("/api/state").json()["tasks"] == []
    assert visitor(app).post("/login", json={"code": code}).status_code == 200  # 跨站的那次没有用掉登录码


# ---------- 总入口和子看板：真实服务器 ----------

@contextmanager
def serving(project, dbp):
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
    app = make(project, dbp, port)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning", timeout_graceful_shutdown=1))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        until(lambda: server.started, what="看板启动")
        yield app, port
    finally:
        server.should_exit = True
        thread.join(15)
        app.state.auto.close()


def ask(port, path, header="", method="GET", body=None):
    """发一个请求，返回还没读正文的回应；调用的地方负责读完或关闭。"""
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
    conn.request(method, path, body, {"Origin": f"http://127.0.0.1:{port}", "Content-Type": "application/json", **({"Cookie": header} if header else {})})
    return conn.getresponse()


def test_child_board_works_through_the_hub_and_checks_login_itself(repo, dbp, tmp_path, nexus_data, monkeypatch):
    monkeypatch.setattr(auth, "STREAM_SEC", 0)
    other, other_db = init_repo(tmp_path / "alpha"), tmp_path / "alpha.db"
    nx.init_db(other_db)
    with serving(other, other_db) as (child, child_port):
        monkeypatch.setattr(routes, "HOME", repo)
        with serving(repo, dbp) as (main, port):
            alpha = hub.Child("alpha", other, "running")
            alpha.port = child_port
            main.state.hub.children = [alpha]
            header = cookie(nexus_data)
            [image] = child.state.chat.files["project"].save("main", 7, [(PNG, "png")])
            paths = ["/", "/chat", "/api/state", "/api/chat/state", f"/api/chat/files/7/{image.name}"]
            for path in [*paths, "/api/stream", "/api/chat/stream"]:
                assert ask(port, "/p/alpha" + path).status == 401, path  # 总入口先拦下
                assert ask(child_port, path).status == 401, path  # 绕过总入口直接访问子看板也不行
            got = {path: (r.status, r.read()) for path in paths for r in [ask(port, "/p/alpha" + path, header)]}
            assert {status for status, _ in got.values()} == {200}
            assert json.loads(got["/api/state"][1])["project"] == str(other) and got[paths[-1]][1] == PNG and b"<title>RelayTern" in got["/"][1]
            assert ask(port, "/p/alpha/api/tasks", header, "POST", json.dumps({"title": "t", "spec": "s"})).status == 200

            streams = [ask(port, "/p/alpha/api/stream", header), ask(child_port, "/api/stream", header)]
            for s in streams:
                assert s.status == 200 and s.readline() == b"retry: 2000\n" and s.readline() == b"data: hello\n"
            chat = ask(port, "/p/alpha/api/chat/stream", header)
            assert chat.status == 200 and chat.readline() == b"retry: 2000\n"
            chat.close()
            nx.create_task(other_db, "变化", "规格")
            for s in streams:
                assert s.readline() == b"\n" and s.readline() == b"data: changed\n"
            assert ask(port, "/p/alpha/api/auth/logout", header, "POST").status == 200  # 在子看板的页面上退出：总入口也一起退出
            assert ask(port, "/api/state", header).status == ask(child_port, "/api/state", header).status == 401
            nx.create_task(other_db, "再变化", "规格")
            for s in streams:  # 开着的事件流也断开，不再推送
                assert s.read().strip() == b""


# ---------- 日志和窗口 ----------

@pytest.mark.parametrize("window, lang", [(True, "zh"), (False, "zh"), (True, "en"), (False, "en")])
def test_login_link_is_only_shown_in_a_window(repo, dbp, nexus_data, monkeypatch, capsys, window, lang):
    """窗口里按系统的语言显示；写进日志的一律是中文（T-152）。"""
    monkeypatch.setenv("NEXUS_LANG", lang)
    apps, real = [], web.create_app
    monkeypatch.setattr(web, "create_app", lambda cfg, name=None: apps.append(real(cfg, name=name)) or apps[-1])
    monkeypatch.setattr(web.usage.Poller, "start", lambda self: None)
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: None)
    monkeypatch.setattr(web.sys.stderr, "isatty", lambda: window, raising=False)
    try:
        web.main(["--project", str(repo), "--db", str(dbp), "--port", "8766"])
    finally:
        for app in apps:
            app.state.chat.shutdown()
            app.state.auto.close()
    err = capsys.readouterr().err
    if window and lang == "en":
        assert err.startswith(f"RelayTern board: http://127.0.0.1:8766  project={repo}  database={dbp}\nOpen the board (works once") and "nxk_" not in err
    else:
        assert "RelayTern 看板：http://127.0.0.1:8766" in err and "nxk_" not in err
    if window:
        [link] = re.findall(r"^http://127\.0\.0\.1:8766/login#(nxc_\S+)$", err, re.M)
        assert apps[0].state.auth.redeem(link)
    else:  # 输出写进日志：launch.py 启动的和总入口代管的
        assert "nxc_" not in err and "/login" not in err
