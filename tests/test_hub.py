"""总入口（H1）：项目清单、子进程（Job Object）、/p/<名称>/ 转发、/api/hub 接口、一个项目一个看板。

子进程用 tests/fake_board.py 代替真实看板（命令通过 Hub 的 command 参数注入）。"""

import ctypes
import http.client
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path

import pytest
import uvicorn
from fastapi import FastAPI
from fastapi.testclient import TestClient

from nexus import config as nx_config
from nexus import hub, web
from nexus.chat import routes
from tests.conftest import board, cookie, decoys, empty_repo, first_line

ROOT = Path(__file__).resolve().parents[1]
FAKE = Path(__file__).with_name("fake_board.py")
PORT = 8765
ORIGIN = f"http://127.0.0.1:{PORT}"


def fake(path, port):
    return [sys.executable, str(FAKE), str(path), str(port)]


def alive(pid: int) -> bool:
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = ctypes.c_void_p
    k32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = k32.OpenProcess(0x00100000 | 0x1000, False, pid)  # SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        return k32.WaitForSingleObject(handle, 0) == 0x102  # WAIT_TIMEOUT：还没结束
    finally:
        k32.CloseHandle(handle)


def until(check, timeout=15.0, what="条件"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if result := check():
            return result
        time.sleep(0.05)
    raise AssertionError(f"{timeout} 秒内没有等到{what}")


def project(root: Path, name: str, mode: str | None = "ok", attached=True) -> Path:
    path = root / name
    path.mkdir(parents=True)
    if attached:  # 真实的 Git 仓库根目录（只有一个空 .git 不算，见 test_scan_classifies_and_skips_install_dir）
        empty_repo(path)
        (path / ".nexus").mkdir()
        (path / ".mcp.json").write_text("{}", encoding="utf-8")
    if mode:
        (path / "fake-mode").write_text(mode, encoding="utf-8")
    return path


def register(data: Path, *entries) -> None:
    (data / "projects.json").write_text(json.dumps([str(e) if isinstance(e, Path) else e for e in entries], ensure_ascii=False),
                                        encoding="utf-8")


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(hub, "CHECK_SEC", 0.1)
    monkeypatch.setattr(hub, "POLL_SEC", 0.1)


@pytest.fixture
def home(tmp_path) -> Path:
    path = tmp_path / "install"
    path.mkdir()
    return path


def hub_app(data: Path, home: Path) -> tuple[FastAPI, hub.Hub]:
    app = FastAPI()
    return app, hub.mount(app, data, home, PORT, command=fake)


def status(client, name):
    return next(p for p in client.get("/api/hub/projects").json()["projects"] if p["name"] == name)


def wait_status(client, name, want, timeout=15.0):
    return until(lambda: (p := status(client, name))["status"] == want and p, timeout, f"{name} 变成 {want}")


# ---------- 项目清单 ----------

def test_scan_classifies_and_skips_install_dir(tmp_path, nexus_data, home):
    root = tmp_path / "projects"
    alpha = project(root, "alpha-dir")
    loose = project(root, "loose", attached=False)
    (loose / ".git").mkdir()  # 是 git 仓库但没有 .mcp.json 和 .nexus/
    dup1, dup2 = project(root, "one"), project(root / "x", "dup")
    fake_git, sub = project(root, "fake-git", attached=False), alpha / "sub"  # sub：alpha 仓库里的子目录，不是仓库根目录
    (fake_git / ".git").mkdir()  # 只是个空目录，不是 Git 仓库
    for p in (fake_git, sub):  # 都有 .mcp.json 和 .nexus/
        (p / ".nexus").mkdir(parents=True)
        (p / ".mcp.json").write_text("{}", encoding="utf-8")
    register(nexus_data, str(home), {"name": "Alpha", "path": str(alpha), "template": "default"}, str(loose),
             str(root / "gone"), {"name": "dup", "path": str(dup1)}, str(dup2), "relative/path", 42, str(alpha),
             str(fake_git), str(sub))
    children = {c.name: c for c in hub.Hub(nexus_data, home, PORT).scan()}
    assert sorted(children) == ["alpha", "dup", "fake-git", "gone", "loose", "sub"]
    assert children["alpha"].status == "starting" and children["alpha"].path == alpha
    for name in ("fake-git", "sub"):
        assert children[name].status == "unattached" and "Git 仓库根目录" in children[name].reason, name
    view = children["loose"].view()
    assert view["status"] == "unattached" and view["label"] == "未接入" and "接入" in view["reason"]
    assert view["attach"] == f'python -m nexus.tools.attach "{loose}"'
    assert children["gone"].view()["label"] == "目录不存在"
    # 名称冲突：两个都叫 dup，都标冲突、都不启动
    dups = [c for c in hub.Hub(nexus_data, home, PORT).scan() if c.name == "dup"]
    assert [c.status for c in dups] == ["conflict", "conflict"] and "dup" in dups[0].reason
    (nexus_data / "projects.json").write_text("{坏的", encoding="utf-8")
    broken = hub.Hub(nexus_data, home, PORT)
    assert broken.scan() == [] and "projects.json" in broken.error


# ---------- 子进程 ----------

def reset_connection(port: int) -> None:  # 请求发到一半就中断（RST）：看板把 traceback 写到 stderr
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.sendall(b"GET /api")
        s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("hh" if os.name == "nt" else "ii", 1, 0))


def test_start_running_exit_stopped_and_restart(tmp_path, nexus_data, home, monkeypatch):
    monkeypatch.setenv("PYTHONIOENCODING", "gbk")  # 中文 Windows 的默认编码；固定下来，结果不随运行测试的环境变
    alpha = project(tmp_path / "projects", "alpha")
    loose = project(tmp_path / "projects", "loose", attached=False)
    register(nexus_data, str(alpha), str(loose))
    app, h = hub_app(nexus_data, home)
    with TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}) as c:
        listing = c.get("/api/hub/projects").json()
        assert listing["hub"] == {"name": "install", "path": str(home)}
        assert {p["name"]: p["status"] for p in listing["projects"]}["loose"] == "unattached"
        running = wait_status(c, "alpha", "running")
        assert running["label"] == "运行中" and "log" not in running
        pid = int((alpha / "pid").read_text())
        assert c.post("/api/hub/projects/alpha/start").status_code == 409  # 运行中的项目不能再启动
        assert c.post("/api/hub/projects/loose/start").status_code == 409
        assert c.post("/api/hub/projects/nope/start").status_code == 404
        until(lambda: reset_connection(h.find("alpha").port) or b"ConnectionResetError" in (nexus_data / "hub" / "alpha.log").read_bytes(),
              what="连接中断写进日志")  # 中文系统的错误说明也要按 UTF-8 写，重启后按 UTF-8 读回
        assert c.post("/p/alpha/exit").json() == {"bye": True}
        stopped = wait_status(c, "alpha", "stopped")
        assert "退出码 7" in stopped["reason"] and stopped["label"] == "已停止"
        assert any("收到 /exit" in line for line in stopped["log"]) and len(stopped["log"]) <= hub.TAIL
        r = c.get("/p/alpha/echo")
        assert r.status_code == 503 and "没有在运行" in r.json()["error"]
        until(lambda: not alive(pid), timeout=5, what="退出的子进程")
        started = c.post("/api/hub/projects/alpha/start")
        assert started.status_code == 200 and started.json()["status"] == "starting"
        wait_status(c, "alpha", "running")
        assert c.get("/p/alpha/echo").status_code == 200
        assert (nexus_data / "hub" / "alpha.log.1").read_text(encoding="utf-8").count("收到 /exit") == 1  # 上一份日志改名保留
        pid = int((alpha / "pid").read_text())  # venv 的 python.exe 是启动器，真正的看板是它的子进程
    until(lambda: not alive(pid), timeout=5, what="总入口退出（on_shutdown）时子进程被结束")


def test_start_timeout_kills_child(tmp_path, nexus_data, home, monkeypatch):
    monkeypatch.setattr(hub, "READY_SEC", 1.0)
    slow = project(tmp_path / "projects", "slow", mode="slow")
    register(nexus_data, str(slow))
    app, h = hub_app(nexus_data, home)
    with TestClient(app, base_url=ORIGIN) as c:
        stopped = wait_status(c, "slow", "stopped")
        assert "没有就绪" in stopped["reason"] and "退出码" in stopped["reason"]  # 结束后取得的退出码一并写进原因
        until(lambda: not alive(int((slow / "pid").read_text())), timeout=5, what="超时的子进程被结束")


def test_late_ready_response_after_deadline_does_not_count(tmp_path, nexus_data, home, monkeypatch):
    """/api/ping 3 秒后才返回 200，就绪时限只有 1 秒：探测只等剩余时间，截止后才到的 200 不算运行中。"""
    monkeypatch.setattr(hub, "READY_SEC", 1.0)
    late = project(tmp_path / "projects", "late", mode="late")
    register(nexus_data, str(late))
    app, h = hub_app(nexus_data, home)
    with TestClient(app, base_url=ORIGIN) as c:
        stopped = wait_status(c, "late", "stopped")  # 以前读响应能再等 5 秒，3 秒时的 200 会被当成运行中
        assert "没有就绪" in stopped["reason"] and "退出码" in stopped["reason"]
    assert hub._probe(1, time.monotonic() - 1) is False  # 已经过了截止时间：不连接也不算就绪


def test_failed_start_retries_new_ports_and_exit3_means_occupied(tmp_path, nexus_data, home):
    bad = project(tmp_path / "projects", "bad", mode="exit1")
    busy = project(tmp_path / "projects", "busy", mode="exit3")
    register(nexus_data, str(bad), str(busy))
    standalone = hub.board_lock(nexus_data, busy)  # 模拟 busy 已有独立看板在运行：它拿着这个项目的看板锁
    assert standalone is not None
    app, h = hub_app(nexus_data, home)
    with TestClient(app, base_url=ORIGIN) as c:
        stopped = wait_status(c, "bad", "stopped")
        assert "退出码 1" in stopped["reason"] and "启动失败" in stopped["log"]
        assert len((bad / "starts").read_text().split()) == hub.ATTEMPTS
        occupied = wait_status(c, "busy", "occupied")
        assert occupied["label"] == "已有独立看板在运行" and "关掉" in occupied["reason"] and "log" not in occupied
        assert len((busy / "starts").read_text().split()) == 1  # 已有看板在运行：不换端口重试
        time.sleep(hub.CHECK_SEC * 5)  # 独立看板还在：一直是「已有独立看板在运行」，「启动」返回 409
        assert status(c, "busy")["status"] == "occupied"
        r = c.post("/api/hub/projects/busy/start")
        assert r.status_code == 409 and "只有已停止的项目可以启动" in r.json()["error"]
        assert len((busy / "starts").read_text().split()) == 1
        (busy / "fake-mode").write_text("ok", encoding="utf-8")
        standalone.close()  # 用户关掉了独立看板：锁释放后变成「已停止」，这时才能启动
        assert "可以点「启动」" in wait_status(c, "busy", "stopped")["reason"]
        assert c.post("/api/hub/projects/busy/start").status_code == 200
        wait_status(c, "busy", "running")


# ---------- 转发 ----------

@pytest.fixture
def running(tmp_path, nexus_data, home):
    alpha = project(tmp_path / "projects", "alpha")
    loose = project(tmp_path / "projects", "loose", attached=False)
    register(nexus_data, str(alpha), str(loose))
    app, h = hub_app(nexus_data, home)
    with TestClient(app, base_url=ORIGIN, headers={"Origin": ORIGIN}) as c:
        wait_status(c, "alpha", "running")
        yield c, h, alpha


def test_forward_get_post_body_query_and_headers(running):
    c, h, _ = running
    port = h.find("alpha").port
    r = c.get("/p/alpha/echo/x?a=1&b=%20c&a=2", headers={"X-Keep": "yes", "Origin": "http://evil.example"})
    assert r.status_code == 200 and r.headers["x-fake"] == "1" and r.headers["set-cookie"] == "a=1"
    assert "keep-alive" not in r.headers  # 上游的逐跳头不转发
    echo = r.json()
    assert echo["method"] == "GET" and echo["path"] == "/echo/x?a=1&b=%20c&a=2"
    sent = {k.lower(): v for k, v in echo["headers"]}
    assert sent["host"] == f"127.0.0.1:{port}" and sent["x-keep"] == "yes"
    assert sent["origin"] == "http://evil.example"  # 别的来源原样转发，由子进程自己的 Guard 拒绝
    r = c.post("/p/alpha/api/tasks", content="中文请求体".encode(), headers={
        "Content-Type": "text/plain; charset=utf-8", "Connection": "keep-alive, X-Drop", "X-Drop": "1", "Keep-Alive": "timeout=1"})
    echo = r.json()
    assert r.status_code == 201 and echo["method"] == "POST" and echo["body"] == "中文请求体"
    sent = {k.lower(): v for k, v in echo["headers"]}
    assert sent["origin"] == f"http://127.0.0.1:{port}"  # 总入口的来源改写成子进程的来源
    assert sent["content-length"] == str(len("中文请求体".encode()))
    assert not {"x-drop", "keep-alive", "connection", "transfer-encoding"} & set(sent)  # 逐跳头和 Connection 里点名的头不转发
    r = c.post("/p/alpha/x", headers={"Origin": f"http://localhost:{PORT}"})
    assert {k.lower(): v for k, v in r.json()["headers"]}["origin"] == f"http://127.0.0.1:{port}"
    for method in ("PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "PROPFIND"):  # 所有方法都原样转发，不在总入口返回 405
        r = c.request(method, "/p/alpha/y?q=1")
        assert r.status_code == 200 and r.json()["method"] == method and r.json()["path"] == "/y?q=1", method
    assert c.head("/p/alpha/y").status_code == 200
    assert c.get("/p/alpha").json()["path"] == "/"  # /p/<名称> 跳到 /p/<名称>/


def test_forward_rejects_bad_paths_unknown_stopped_and_big_bodies(running, monkeypatch):
    c, h, _ = running
    for bad in ("/p/alpha/%2e%2e/x", "/p/alpha/a/%2E%2E", "/p/alpha/a%5cb", "/p/alpha/a\\b", "/p/alpha//etc",
                "/p/alpha/http://evil/", "/p/alpha/a/%2e%2e%2fb"):
        r = c.get(bad)
        assert r.status_code == 400 and "路径不合法" in r.json()["error"], bad
    r = c.get("/p/nope/api/state")
    assert r.status_code == 404 and "nope" in r.json()["error"]
    r = c.get("/p/loose/api/state")
    assert r.status_code == 503 and "未接入" in r.json()["error"] and "接入" in r.json()["error"]
    monkeypatch.setattr(hub, "MAX_BODY", 10)
    assert c.post("/p/alpha/x", content=b"x" * 10).status_code == 201
    r = c.post("/p/alpha/x", content=b"x" * 11)
    assert r.status_code == 413 and "太大" in r.json()["error"]
    r = c.post("/p/alpha/x", content=iter([b"x" * 6, b"x" * 6]))  # 分块上传（没有 Content-Length）也按实际大小拒绝
    assert r.status_code == 413


def test_slashless_project_path_redirects(running):  # H2：页面按 /p/<名称>/ 算项目前缀，没有斜杠时先跳转
    c, _, _ = running
    for path, want in (("/p/alpha", "/p/alpha/"), ("/p/alpha?x=1", "/p/alpha/?x=1"), ("/p/loose", "/p/loose/")):
        r = c.get(path, follow_redirects=False)
        assert r.status_code == 307 and r.headers["location"] == want, path
    assert c.get("/p/alpha").json()["path"] == "/"
    for bad in ("/p/Alpha", "/p/a%5cb", "/p/a.b"):  # 名称只认小写字母、数字和 -，不会跳到别处
        r = c.get(bad, follow_redirects=False)
        assert r.status_code == 404 and "location" not in r.headers, bad


def test_real_board_pages_open_under_project_path(running, repo, dbp, nexus_data):
    """总入口把 /p/<名称>/ 转发给真实看板：工作台和群聊页照常打开；旧看板已删除（T-125），那里的 /classic 也是 404。"""
    c, h, _ = running
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    app = web.create_app(nx_config.Config(project=repo, db=dbp, agent=None, stale_min=45, web_port=port))
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        until(lambda: server.started, what="真实看板启动")
        h.find("alpha").port = port  # 子进程仍是假看板，只把转发的目标换成真实看板
        assert c.get("/p/alpha/api/state").status_code == 401  # 子看板自己也校验登录（T-134）
        c.headers["Cookie"] = cookie(nexus_data)
        static = ROOT / "nexus" / "static"
        for path, name in (("", "v5.html"), ("v5", "v5.html"), ("chat", "chat.html")):
            r = c.get(f"/p/alpha/{path}")
            assert r.status_code == 200 and r.content == (static / name).read_bytes(), path
        assert c.get("/p/alpha/api/state").json()["project"] == str(repo)
        assert c.get("/p/alpha/classic").status_code == 404
    finally:
        server.should_exit = True
        thread.join(10)


def test_stopped_project_page_is_html_for_browsers_json_for_api(running):  # H2：浏览器打开页面给中文说明页，接口请求仍是 503 JSON
    c, h, _ = running
    browser = {"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}
    r = c.get("/p/loose/", headers=browser)
    assert r.status_code == 503 and r.headers["content-type"].startswith("text/html")
    page = r.text
    assert "项目 loose 的后台未运行" in page and "未接入" in page and '<a href="/#projects">返回总入口</a>' in page
    assert "http://" not in page and "https://" not in page and "src=" not in page  # 不引用外部地址
    r = c.get("/p/loose/api/state")
    assert r.status_code == 503 and "未接入" in r.json()["error"]
    r = c.get("/p/loose/api/state", headers={"Accept": "application/json"})
    assert r.status_code == 503 and r.headers["content-type"].startswith("application/json")
    loose = h.find("loose")
    loose.reason = '<script>alert("x")</script> & <img src=x onerror=alert(1)>'
    page = c.get("/p/loose/", headers=browser).text
    assert "<script>" not in page and "<img" not in page
    assert "&lt;script&gt;alert(&quot;x&quot;)&lt;/script&gt; &amp; &lt;img src=x onerror=alert(1)&gt;" in page
    assert c.get("/p/alpha/echo", headers=browser).json()["path"] == "/echo"  # 运行中的项目照常转发


# ---------- 真实服务器：流式转发和断开 ----------

@pytest.fixture
def live(tmp_path, nexus_data, home):
    alpha = project(tmp_path / "projects", "alpha")
    register(nexus_data, str(alpha))
    app, h = hub_app(nexus_data, home)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    until(lambda: server.started, what="总入口启动")
    until(lambda: h.find("alpha").status == "running", what="alpha 运行")
    yield port, h, alpha
    server.should_exit = True
    thread.join(10)


def receive(sock: socket.socket, done, timeout: float = 5) -> bytes:
    """一直收到 done(已经收到的内容) 为真。对方断开（recv 返回空内容）或到时间就失败，写出已经收到的内容（T-129）。"""
    got, deadline = b"", time.monotonic() + timeout
    while not done(got):
        left = deadline - time.monotonic()
        assert left > 0, f"{timeout} 秒内没有收完，已经收到：{got!r}"
        sock.settimeout(left)
        try:
            chunk = sock.recv(4096)
        except TimeoutError:
            continue  # 回到上面，按到时间处理
        assert chunk, f"对方提前断开，已经收到：{got!r}"
        got += chunk
    return got


def test_sse_chunks_stream_and_client_disconnect_closes_upstream(live):
    port, h, alpha = live
    sock = socket.create_connection(("127.0.0.1", port), timeout=5)
    sock.sendall(f"GET /p/alpha/sse HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
    start = time.monotonic()
    got = receive(sock, lambda got: got.count(b"data: ") >= 3)
    assert time.monotonic() - start < 3  # 上游要 30 秒才写完，分块边读边发
    head = got.split(b"\r\n\r\n")[0].decode().lower()
    assert head.startswith("http/1.1 200") and "text/event-stream" in head and "transfer-encoding: chunked" in head
    assert not (alpha / "sse-closed").exists()
    sock.close()
    until(lambda: (alpha / "sse-closed").exists(), timeout=10, what="上游连接被关闭")


@pytest.mark.parametrize("ending,message", [("close", "对方提前断开"), ("trickle", "5 秒内没有收完")])
def test_sse_test_fails_in_time_when_peer_stops(tmp_path, ending, message):
    """T-129：对方只发了一段就断开、或者之后一直只发别的内容时，上面那个测试在 10 秒内失败，并写出已经收到的内容，不会一直运行。"""
    over = threading.Event()

    def serve():
        conn = listener.accept()[0]
        with conn, suppress(OSError):  # 上面的测试失败以后，对方可能已经关了连接
            conn.settimeout(5)  # 不会沿用 listener 的超时
            conn.recv(4096)
            conn.sendall(b"HTTP/1.1 200 OK\r\n\r\ndata: 0\n\n")
            while ending == "trickle" and not over.wait(0.5):
                conn.sendall(b": ping\n\n")

    with socket.create_server(("127.0.0.1", 0)) as listener:
        listener.settimeout(5)
        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        started = time.monotonic()
        try:
            with pytest.raises(AssertionError, match=f"{message}，已经收到：.*data: 0"):
                test_sse_chunks_stream_and_client_disconnect_closes_upstream((listener.getsockname()[1], None, tmp_path))
        finally:
            over.set()
        assert time.monotonic() - started < 10
        thread.join(5)


def test_raw_dotdot_path_rejected_on_real_server(live):
    port, _, _ = live
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    for path in ("/p/alpha/../api/state", "/p/alpha/a/..", "/p/alpha//x"):
        conn.request("GET", path)
        r = conn.getresponse()
        assert r.status == 400, path
        r.read()
    conn.close()


# ---------- 真实的启动命令 ----------

def test_default_command_ignores_modules_in_working_directory(tmp_path, nexus_data, home, monkeypatch):
    """T-093：项目（路径含空格）和子进程的工作目录里都有 mcp.py、nexus/ 等同名文件，启动的仍是真正的 nexus.web。"""
    monkeypatch.delenv("PYTHONSAFEPATH", raising=False)  # PYTHONPATH 指向当前这份代码（conftest），排在当前目录之后，不影响判断
    alpha = project(tmp_path / "my projects", "alpha")
    markers = [decoys(alpha), decoys(home)]
    monkeypatch.setattr(hub, "INSTALL", home)
    register(nexus_data, str(alpha))
    h = hub.Hub(nexus_data, home, PORT)
    try:
        with hub.board_lock(nexus_data, alpha):  # 占住看板锁：真正的看板加载完以退出码 3 结束，不会去查额度
            h.children = h.scan()
            h._launch(h.children[0])
        assert h.children[0].status == "occupied", h.children[0].view()
    finally:
        h.close()
    assert "这个项目已有看板在运行" in (nexus_data / "hub" / "alpha.log").read_text(encoding="utf-8")
    assert not any(m.exists() for m in markers)


# ---------- 只在总入口 ----------

def test_only_install_board_has_hub_api(repo, dbp, monkeypatch):
    cfg = nx_config.Config(project=repo, db=dbp, agent=None, stale_min=45, web_port=PORT)
    assert repo.resolve() != routes.HOME
    with board(web.create_app(cfg)) as c:
        assert c.get("/api/hub/projects").status_code == 404
        assert c.get("/p/x/api/state").status_code == 404
    monkeypatch.setattr(routes, "HOME", repo)
    app = web.create_app(cfg)
    with board(app) as c:
        r = c.get("/api/hub/projects")
        assert r.status_code == 200 and r.json()["projects"] == []  # 只有安装目录自己：跳过
        assert app.state.hub.home == repo


# ---------- 总入口退出：Job Object ----------

DRIVER = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from nexus import hub
fake = sys.argv[4]
h = hub.Hub(Path(sys.argv[2]), Path(sys.argv[3]), 8765, command=lambda p, port: [sys.executable, fake, str(p), str(port)])
h.start_all()
while any(c.status == "starting" for c in h.children):
    time.sleep(0.05)
print(",".join(c.status for c in h.children), flush=True)
time.sleep(120)
"""


def test_children_and_descendants_die_when_hub_is_killed(tmp_path, nexus_data, home):
    """总入口被强制结束（不走任何清理代码）：Windows 上 job 句柄随进程关闭，子进程和它调起的进程都被结束。"""
    alpha = project(tmp_path / "projects", "alpha", mode="grandchild")
    register(nexus_data, str(alpha))
    driver = subprocess.Popen([sys.executable, "-c", DRIVER, str(ROOT), str(nexus_data), str(home), str(FAKE)],
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=os.name != "nt")
    try:
        line = first_line(driver, 60).decode().strip()
        assert line == "running", line
        child, grandchild = (int((alpha / f).read_text()) for f in ("pid", "grandchild"))
        assert alive(child) and alive(grandchild)
    finally:
        driver.kill()
        driver.wait(10)
    if os.name != "nt":
        for pid in (child, grandchild):
            try:
                os.kill(pid, 9)
            except OSError:
                pass
        pytest.skip("非 Windows 没有 Job Object：总入口正常退出时先让看板自己收尾再结束进程组（见下面两个测试）")
    until(lambda: not alive(child) and not alive(grandchild), timeout=10, what="子进程和孙进程结束")


def test_close_terminates_boards_first_then_kills_process_groups(tmp_path, home, monkeypatch):
    """非 Windows 的关停顺序：先 SIGTERM 让看板走正常退出（它会结束在独立会话里调起的 agent），限时等待后才 SIGKILL 进程组。"""
    events, procs = [], {}

    class Proc:
        def __init__(self, pid, graceful):
            self.pid, self.graceful, self.returncode = pid, graceful, None
            procs[pid] = self

        def poll(self):
            return self.returncode

        def terminate(self):
            events.append(("terminate", self.pid))
            self.returncode = 0 if self.graceful else None

        def wait(self, timeout=None):
            if self.returncode is None:
                time.sleep(timeout)
                raise subprocess.TimeoutExpired("board", timeout)
            return self.returncode

    def killpg(pid, sig):
        events.append(("killpg", pid, sig))
        procs[pid].returncode = -sig

    monkeypatch.setattr(hub, "WINDOWS", False)
    monkeypatch.setattr(hub, "STOP_SEC", 0.5)
    monkeypatch.setattr(hub.os, "killpg", killpg, raising=False)
    h = hub.Hub(tmp_path, home, PORT)
    for pid, graceful in ((101, True), (102, False)):  # 102 不肯退出
        child = hub.Child(f"p{pid}", tmp_path, "running")
        child.proc = Proc(pid, graceful)
        h.children.append(child)
    h.children.append(hub.Child("loose", tmp_path, "unattached"))  # 没有子进程的项目
    started = time.monotonic()
    h.close()
    assert 0.4 < time.monotonic() - started < 3  # 不肯退出的看板最多等 STOP_SEC
    assert events == [("terminate", 101), ("terminate", 102), ("killpg", 101, 9), ("killpg", 102, 9)]


@pytest.mark.skipif(os.name == "nt", reason="Windows 由 Job Object 结束整棵进程树（见 test_children_and_descendants_die_when_hub_is_killed）")
def test_hub_shutdown_lets_board_stop_agents_in_other_sessions(tmp_path, nexus_data, home):
    alpha = project(tmp_path / "projects", "alpha", mode="agent")
    register(nexus_data, str(alpha))
    app, h = hub_app(nexus_data, home)
    with TestClient(app, base_url=ORIGIN) as c:
        wait_status(c, "alpha", "running")
        agent = int((alpha / "grandchild").read_text())
        assert alive(agent)
    assert (alpha / "terminated").exists()  # 总入口退出时看板收到 SIGTERM，走了自己的收尾
    until(lambda: not alive(agent), timeout=5, what="看板在独立会话里调起的 agent 被结束")


# ---------- 一个项目一个看板 ----------

def test_second_board_for_same_project_exits_with_code_3(repo, dbp, nexus_data, monkeypatch, capsys):
    apps, runs = [], []
    monkeypatch.setattr(web.usage.Poller, "start", lambda self: None)
    real = web.create_app
    monkeypatch.setattr(web, "create_app", lambda cfg, name=None: apps.append(real(cfg, name=name)) or apps[-1])
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: runs.append(hub.board_lock(nexus_data, repo)))
    try:
        web.main(["--project", str(repo), "--db", str(dbp)])  # 第一个看板：拿到锁，进入 uvicorn.run
        assert runs == [None]  # 运行期间别人拿不到同一把锁
        held = hub.board_lock(nexus_data, Path(str(repo).upper()) if os.name == "nt" else repo)  # Windows 上大小写不同也是同一个项目
        assert held is not None
        with pytest.raises(SystemExit) as exc:
            web.main(["--project", str(repo), "--db", str(dbp)])
        assert exc.value.code == 3 and "这个项目已有看板在运行" in capsys.readouterr().err
        assert len(runs) == 1
        held.close()
    finally:
        for app in apps:
            app.state.chat.shutdown()
            app.state.auto.close()
