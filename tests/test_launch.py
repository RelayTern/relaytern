"""在后台启动、重启和关闭看板（T-103）：nexus/tools/launch.py，以及总入口的 /api/hub/restart、/api/hub/stop。

看板用 tests/fake_launched.py 代替，全部在临时目录和空闲端口上运行；浏览器和提示框换成记录。"""

import ctypes
import functools
import http.client
import json
import os
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from nexus import auth, config, hub, web
from nexus.chat import routes
from nexus.tools import attach, launch
from tests.conftest import board, cookie, init_repo
from tests.test_hub import alive, project, register, until

ROOT = Path(__file__).resolve().parents[1]
FAKE = Path(__file__).with_name("fake_launched.py")
SECRET = "ghp_" + "T103secret" * 2


@functools.cache
def logged_in(data):  # 每个数据目录只登录一次：看板重启以后还用这一个（T-134）
    return cookie(Path(data))


def call(port, method, path, origin=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request(method, path, headers={"Cookie": logged_in(os.environ["NEXUS_DATA_DIR"]), **({"Origin": origin} if origin else {})})
        r = conn.getresponse()
        return r.status, json.loads(r.read())
    finally:
        conn.close()


def pids(home):
    return [int(x) for x in (home / "starts").read_text().split()] if (home / "starts").exists() else []


@pytest.fixture
def desk(tmp_path, nexus_data, monkeypatch):
    """一台「电脑」：launch.main() 照真实的走，只把安装目录和看板命令换成假的。"""
    home = init_repo(tmp_path / "install")
    with socket.create_server(("127.0.0.1", 0)) as s:
        port = s.getsockname()[1]
    d = SimpleNamespace(home=home, port=port, data=nexus_data, log=nexus_data / "board.log", opened=[], codes=[], alerts=[], commands=[], threads=[])
    real = launch.run

    def run(install, p, data, command):
        d.commands.append(command)
        real(home, p, data, [sys.executable, str(FAKE), str(home), str(p), "--launched"])

    def start():
        d.threads.append(threading.Thread(target=launch.main, daemon=True))
        d.threads[-1].start()
        return d.threads[-1]

    def finish(thread, timeout=30):
        thread.join(timeout)
        assert not thread.is_alive(), "launch.py 没有结束"

    # GitHub Actions 里的仓库所有者叫 RelayTern，日志脱敏时会把同名的产品名也遮住。
    for name in list(os.environ):
        if name.startswith("GITHUB_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("NEXUS_WEB_PORT", str(port))
    monkeypatch.setattr(launch, "run", run)
    monkeypatch.setattr(launch, "alert", d.alerts.append)

    def opened(link):  # 地址和登录码分开记
        url, _, code = link.partition("#")
        d.codes.append(code)
        d.opened.append((url, launch.answers(home, port)))

    monkeypatch.setattr(launch.webbrowser, "open", opened)
    d.mode = lambda m: (home / "fake-mode").write_text(m, encoding="utf-8")
    d.start, d.finish, d.url = start, finish, f"http://127.0.0.1:{port}"
    d.login = d.url + "/login"
    yield d
    for pid in pids(home):
        if alive(pid):
            os.kill(pid, 9)
    for t in d.threads:
        t.join(20)


# ---------- 五种情况 ----------

def test_normal_start_opens_browser_when_ready_and_ends_on_close(desk):
    desk.mode("ok")
    t = desk.start()
    until(lambda: desk.opened, what="打开浏览器")
    assert desk.opened == [(desk.login, True)]  # 打开时看板已经能访问
    assert auth.Auth(desk.data, desk.home).redeem(desk.codes[0])  # 链接里的登录码能登录，不用输入任何东西（T-134）
    command = desk.commands[0]
    assert command[1:4] == ["-P", "-m", "nexus.web"] and command[-3:] == ["--port", str(desk.port), "--launched"]
    assert os.name != "nt" or Path(command[0]).name == "python.exe"  # 不是 pythonw：子进程要有控制台可以共用
    call(desk.port, "GET", "/exit/0")
    desk.finish(t)
    assert not desk.alerts and len(pids(desk.home)) == 1 and "看板已关闭" in desk.log.read_text(encoding="utf-8")
    hub._lock(desk.data / "launch.lock").close()  # 锁已经释放


def test_already_running_only_opens_browser(desk):
    desk.mode("ok")
    first = desk.start()
    until(lambda: desk.opened, what="打开浏览器")
    desk.finish(desk.start())  # 再双击一次
    assert desk.opened == [(desk.login, True)] * 2 and len(pids(desk.home)) == 1 and first.is_alive() and not desk.alerts
    a = auth.Auth(desk.data, desk.home)
    assert desk.codes[0] != desk.codes[1] and all(map(a.redeem, desk.codes))  # 每次打开都是新的登录码
    call(desk.port, "GET", "/exit/0")
    desk.finish(first)
    alone = subprocess.Popen([sys.executable, str(FAKE), str(desk.home), str(desk.port)], stdout=subprocess.DEVNULL)  # 像 --console 那样单独开着的
    try:
        until(lambda: launch.answers(desk.home, desk.port), what="单独的看板")
        desk.finish(desk.start())
        assert len(desk.opened) == 3 and len(pids(desk.home)) == 2 and not desk.alerts and alone.poll() is None
    finally:
        call(desk.port, "GET", "/exit/0")
        alone.wait(10)


def test_second_start_while_first_is_still_starting(desk):
    desk.mode("ok")
    threads = [desk.start(), desk.start()]
    until(lambda: len(desk.opened) == 2, what="两次都打开浏览器")
    assert len(pids(desk.home)) == 1 and not desk.alerts
    call(desk.port, "GET", "/exit/0")
    for t in threads:
        desk.finish(t)


def test_port_taken_by_another_program(desk):
    desk.mode("ok")
    server = ThreadingHTTPServer(("127.0.0.1", desk.port), BaseHTTPRequestHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        desk.finish(desk.start())
    finally:
        server.shutdown()
        server.server_close()
    [text] = desk.alerts
    assert f"端口 {desk.port} 已被占用" in text and str(desk.log) in text and "start-nexus.bat" in text
    assert not desk.opened and not pids(desk.home)


def test_failed_start_shows_reason_and_last_lines(desk):
    desk.log.write_text("--- 昨天 启动看板\n上一次的输出\n", encoding="utf-8")
    desk.mode("crash")
    desk.finish(desk.start())
    [text] = desk.alerts
    assert "看板启动失败（退出码 5）" in text and "启动失败：配置有误" in text and str(desk.log) in text
    assert "上一次的输出" not in text and "上一次的输出" in desk.log.read_text(encoding="utf-8")  # 只写这一次的
    assert not desk.opened and len(pids(desk.home)) == 1


def test_start_timeout_and_foreign_lock(desk, monkeypatch):
    monkeypatch.setattr(launch, "READY_SEC", 3.0)
    monkeypatch.setattr(launch, "OTHER_SEC", 0.5)
    desk.mode("silent")
    desk.finish(desk.start())
    assert "没有就绪" in desk.alerts[0]
    until(lambda: not alive(pids(desk.home)[0]), 10, "没有就绪的看板被结束")  # .venv 的 python.exe 只是外壳，launch.py 等到它退出时，真正的解释器可能还差一点才结束
    desk.mode("occupied")  # 看板锁被别的看板拿着，而且不在这个端口上
    desk.finish(desk.start())
    assert "已有看板在运行" in desk.alerts[1] and len(desk.alerts) == 2 and not desk.opened


def test_crash_while_running_is_reported_and_not_restarted(desk):
    desk.mode("ok")
    t = desk.start()
    until(lambda: desk.opened, what="打开浏览器")
    call(desk.port, "GET", "/exit/9")
    desk.finish(t)
    [text] = desk.alerts
    assert "意外退出（退出码 9）" in text and "收到退出请求" in text and str(desk.log) in text
    assert len(pids(desk.home)) == 1 and len(desk.opened) == 1


def test_closed_before_launcher_saw_it_ready_is_not_a_failure(desk):
    desk.mode("closed")
    desk.finish(desk.start())
    assert not desk.alerts and "看板已关闭" in desk.log.read_text(encoding="utf-8")


def test_unexpected_error_is_shown(desk, monkeypatch):
    def broken(*args):
        raise ImportError("nexus.hub 坏了")
    monkeypatch.setattr(launch, "run", broken)
    launch.main()
    monkeypatch.setenv("NEXUS_DATA_DIR", "relative")
    launch.main()
    assert "nexus.hub 坏了" in desk.alerts[0] and "绝对路径" in desk.alerts[1]


def test_data_dir_defaults_next_to_install_and_env_overrides(tmp_path, monkeypatch):
    install, seen, alerts = tmp_path / "apps" / "Nexus", [], []
    monkeypatch.setattr(launch, "INSTALL", install)
    monkeypatch.setattr(launch, "run", lambda home, port, data, command: seen.append((home, data)))
    monkeypatch.setattr(launch, "alert", alerts.append)
    monkeypatch.delenv("NEXUS_DATA_DIR")
    launch.main()
    monkeypatch.setenv("NEXUS_DATA_DIR", str(tmp_path / "mine"))
    launch.main()
    assert seen == [(install, tmp_path / "apps" / "NexusData"), (install, tmp_path / "mine")] and not alerts


# ---------- 重启和关闭：真正的 nexus.web ----------

def test_restart_then_stop_leaves_nothing_behind(desk, tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", SECRET)
    alpha = project(tmp_path / "projects", "alpha", mode="grandchild")
    register(desk.data, str(alpha))
    desk.mode("board")

    def ready(boot=""):
        def check():
            try:
                status, data = call(desk.port, "GET", "/api/hub/projects")
            except OSError:
                return None
            return status == 200 and data["boot"] != boot and data["projects"][0]["status"] == "running" and data
        return until(check, 60, "总入口和子看板运行")

    def family():
        return [pids(desk.home)[-1], int((alpha / "pid").read_text()), int((alpha / "grandchild").read_text())]

    def stream():  # 开着的页面：事件流不会自己断，不能挡住退出
        s = socket.create_connection(("127.0.0.1", desk.port), timeout=10)
        s.sendall(f"GET /api/stream HTTP/1.1\r\nHost: 127.0.0.1:{desk.port}\r\nCookie: {logged_in(str(desk.data))}\r\n\r\n".encode())
        assert b"200" in s.recv(4096)
        return s

    t = desk.start()
    before = ready()
    assert before["launched"] is True
    old = family()
    assert all(map(alive, old))
    until(lambda: desk.codes, what="打开浏览器")
    for status in (200, 401):  # 用打开浏览器的那个登录码登录，再用一次；后面查日志里有没有它
        conn = http.client.HTTPConnection("127.0.0.1", desk.port, timeout=10)
        conn.request("POST", "/login", json.dumps({"code": desk.codes[0]}), {"Origin": desk.url})
        assert conn.getresponse().status == status
        conn.close()
    for path in ("/api/hub/restart", "/api/hub/stop"):  # 没有本看板的 Origin：什么都不发生
        for origin in (None, "http://evil.example", "http://127.0.0.1:1"):
            assert call(desk.port, "POST", path, origin)[0] == 403
        assert call(desk.port, "GET", path)[0] in (404, 405)
    assert ready()["boot"] == before["boot"]

    page = stream()
    status, reply = call(desk.port, "POST", "/api/hub/restart", desk.url)
    assert status == 200 and reply == {"boot": before["boot"]}
    after = ready(before["boot"])  # 重启以后，原来的登录还有效（T-134）
    page.close()
    new = family()
    assert not set(old) & set(new) and all(map(alive, new)) and len(pids(desk.home)) == 2
    until(lambda: not any(map(alive, old)), 10, "旧的看板和它的子进程都结束")
    assert launch.answers(desk.home, desk.port) and len(desk.opened) == 1  # 重启不另外打开标签页

    page = stream()
    assert call(desk.port, "POST", "/api/hub/stop", desk.url) == (200, {"boot": after["boot"]})
    desk.finish(t, 60)
    page.close()
    until(lambda: not any(map(alive, new)), 10, "看板和它的子进程都结束")
    assert not desk.alerts and len(pids(desk.home)) == 2
    hub.board_lock(desk.data, desk.home).close()  # 看板锁已释放
    text = desk.log.read_text(encoding="utf-8")
    assert "重启看板" in text and "看板已关闭" in text and SECRET not in text and "GITHUB_TOKEN" not in text and "PATH=" not in text
    logs = "".join(p.read_text(encoding="utf-8", errors="replace") for p in desk.data.rglob("*.log*"))  # 看板和子看板的所有日志
    assert "RelayTern 看板：http://" in logs and "nxc_" not in logs and "nxk_" not in logs
    for private in (auth.owner_key(desk.data), desk.codes[0], logged_in(str(desk.data)).partition("=")[2]):
        assert private not in logs

    t = desk.start()  # 能再次启动
    ready(after["boot"])
    assert call(desk.port, "POST", "/api/hub/stop", desk.url)[0] == 200
    desk.finish(t, 60)
    assert not desk.alerts


def test_only_launched_hub_can_leave(repo, dbp, monkeypatch):
    cfg = config.Config(project=repo, db=dbp, agent=None, stale_min=45, web_port=8765)
    with board(web.create_app(cfg)) as c:  # 普通项目的看板：没有这两个接口
        for name in ("restart", "stop"):
            assert c.post(f"/api/hub/{name}").status_code in (404, 405)
    monkeypatch.setattr(routes, "HOME", repo)
    monkeypatch.setattr(hub, "LEAVE_SEC", 1e6)  # 到时间会结束整个进程，测试里不能真的到
    app = web.create_app(cfg)
    with board(app) as c:
        assert c.get("/api/hub/projects").json()["launched"] is False
        for name in ("restart", "stop"):
            r = c.post(f"/api/hub/{name}")
            assert r.status_code == 409 and "launch.py" in r.json()["error"]
        assert app.state.hub.code == 1  # 没人点就停了：launch.py 当成意外退出
        server = app.state.hub.server = SimpleNamespace(should_exit=False)
        assert c.get("/api/hub/projects").json()["launched"] is True
        for origin in ("", "http://evil.example", "null"):
            assert c.post("/api/hub/restart", headers={"Origin": origin}).status_code == 403
        assert not server.should_exit
        assert c.post("/api/hub/restart").status_code == 200 and server.should_exit and app.state.hub.code == hub.RESTART
        assert c.post("/api/hub/stop").status_code == 200 and app.state.hub.code == hub.RESTART  # 已经在退出：以先点的为准


# ---------- 不显示窗口 ----------

DRIVER = """
import sys, os
from pathlib import Path
from nexus.tools import launch
home, port, data, fake, python = Path(sys.argv[1]), int(sys.argv[2]), Path(sys.argv[3]), sys.argv[4], sys.argv[5]
(home / "launcher").write_text(str(os.getpid()))
launch.webbrowser.open = lambda url: (home / "opened").write_text(url)
launch.alert = lambda text: (home / "alert").write_text(text, encoding="utf-8")
real = launch.run
launch.run = lambda *a: real(home, port, data, [python, fake, str(home), str(port)])
launch.main()
"""


@pytest.mark.skipif(os.name != "nt", reason="控制台窗口只有 Windows 上才有")
def test_no_visible_window_for_board_and_children(desk):
    desk.mode("console")
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    launcher = subprocess.Popen([str(pythonw), "-c", DRIVER, str(desk.home), str(desk.port), str(desk.data), str(FAKE), sys.executable])
    try:
        until(lambda: (desk.home / "opened").exists() or (desk.home / "alert").exists(), 60, "看板就绪")
        assert not (desk.home / "alert").exists(), (desk.home / "alert").read_text(encoding="utf-8")
        for name in ("board", "git", "cli", "child"):  # 窗口句柄 0：没有窗口；有控制台：再启动控制台程序也不会弹出新窗口
            assert (desk.home / f"window-{name}").read_text() == "0 1", name
        ours, seen = {launcher.pid, int((desk.home / "launcher").read_text()), *pids(desk.home)}, []
        user32 = ctypes.WinDLL("user32")
        proto = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p)
        user32.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
        user32.IsWindowVisible.argtypes = [ctypes.c_void_p]

        def visit(hwnd, _):
            pid = ctypes.c_ulong()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value in ours and user32.IsWindowVisible(hwnd):
                seen.append(pid.value)
            return 1
        user32.EnumWindows(proto(visit), None)
        assert not seen
        call(desk.port, "GET", "/exit/0")
        assert launcher.wait(30) == 0
    finally:
        launcher.kill()
        launcher.wait(10)
    until(lambda: not any(map(alive, pids(desk.home))), 10, "看板结束")


def test_board_dies_with_the_launcher(desk):
    """launch.py 被强制结束（例如在任务管理器里）：Windows 关闭 job 句柄，看板一起结束。"""
    if os.name != "nt":
        pytest.skip("非 Windows 没有 Job Object")
    desk.mode("ok")
    launcher = subprocess.Popen([sys.executable, "-c", DRIVER, str(desk.home), str(desk.port), str(desk.data), str(FAKE), sys.executable])
    until(lambda: (desk.home / "opened").exists(), 60, "看板就绪")
    os.kill(int((desk.home / "launcher").read_text()), 9)
    launcher.wait(10)
    until(lambda: not alive(pids(desk.home)[0]), 10, "看板结束")


# ---------- 日志 ----------

def test_log_rotates_at_5_mb_and_keeps_one_old_copy(tmp_path):
    path, old = tmp_path / "data" / "board.log", tmp_path / "data" / "board.log.1"
    log = launch.Log(path)
    assert launch.LIMIT == 5 * 1024 * 1024
    chunk = b"x" * 1023 + b"\n"
    for _ in range(5 * 1024):
        log.write(chunk)
    assert path.stat().st_size == launch.LIMIT and not old.exists()
    log.write(b"second\n")
    assert old.stat().st_size == launch.LIMIT and path.read_bytes() == b"second\n"
    log.out.close()
    path.write_bytes(b"y" * launch.LIMIT)  # 上一次运行留下的大文件：接着写时轮换，只留最近的上一份
    log = launch.Log(path)
    log.mark("启动看板")
    log.out.close()
    assert old.read_bytes()[:1] == b"y" and path.stat().st_size < 100
    assert sorted(p.name for p in path.parent.iterdir()) == ["board.log", "board.log.1"]


def test_board_output_goes_through_rotation(desk, monkeypatch):
    monkeypatch.setattr(launch, "LIMIT", 200)
    desk.log.write_bytes(b"z" * 190)
    desk.mode("crash")
    desk.finish(desk.start())
    assert (desk.data / "board.log.1").read_bytes() == b"z" * 190 and "配置有误" in desk.log.read_text(encoding="utf-8")


@pytest.mark.parametrize("name, value, reason", [
    ("NEXUS_STALE_MIN", SECRET, "不是整数；请改成 1~10080 之间的整数"),
    ("NEXUS_STALE_MIN", "099999", "超出范围；请改成 1~10080 之间的整数"),  # 报错里是整理过的 99999
    ("NEXUS_AGENT", "两段 it's " + SECRET, "无效；只能是 codex / claude / agy 之一"),
    ("NEXUS_AGENT", "x y", "无效；只能是 codex / claude / agy 之一"),
])
def test_log_never_contains_environment_values_or_tokens(desk, monkeypatch, name, value, reason):
    key = "-----BEGIN KEY-----\nT103firstLine\nT103secondLine\n-----END KEY-----"
    folder = "D:\\T103数据\\my folder"
    for k, v in ((name, value), ("T103_TOKEN", "T103plainValue-without-known-prefix"), ("T103_KEY", key), ("T103_PATH", folder)):
        monkeypatch.setenv(k, v)
    desk.mode("leak")
    desk.finish(desk.start())
    raw = desk.log.read_bytes()
    text = raw.decode("utf-8", "replace")
    for secret in (SECRET, "99999", "x y", "T103plain", "known-prefix", "T103firstLine", "T103secondLine", "my folder", "someone", "hunter2", "Z9Z9"):
        assert secret not in text, secret
    assert "T103数据".encode("mbcs" if os.name == "nt" else "utf-8") not in raw and "T103数据" not in text
    assert f"RelayTern 看板启动失败：{name}=*** {reason}" in text  # 原因还在，能照着改
    assert "原样 %T103_TOKEN%" in text and "分段 %T103_TOKEN% 结束" in text and "https://***@example.com/x.git ghp_***" in text
    [shown] = desk.alerts  # 提示框里是同一份日志的最后几行
    assert "看板启动失败（退出码 2）" in shown and f"{name}=*** {reason}" in shown and value not in shown


def test_board_tests_ignore_callers_database(desk, tmp_path, monkeypatch):
    """调用者的 NEXUS_DB 可能指向真正的任务库：假看板不能碰它。"""
    outside = tmp_path / "caller" / "nexus.db"
    monkeypatch.setenv("NEXUS_DB", str(outside))
    desk.mode("board")
    t = desk.start()
    until(lambda: desk.opened, 60, "打开浏览器")
    assert call(desk.port, "POST", "/api/hub/stop", desk.url)[0] == 200
    desk.finish(t, 60)
    assert not outside.parent.exists() and (desk.home / "runtime" / "nexus.db").is_file() and not desk.alerts


def test_tail_limits_lines_and_handles_missing_file(tmp_path):
    path = tmp_path / "board.log"
    assert launch.tail(path) == "（没有日志）"
    path.write_bytes(("--- 旧的\n旧内容\n--- 新的\n" + "".join(f"第 {i} 行\r\n" for i in range(50)) + "长" * 1000).encode() + b"\xff")
    lines = launch.tail(path).split("\n")
    assert len(lines) == launch.TAIL and lines[0] == "第 39 行" and len(lines[-1]) == 300


# ---------- 启动脚本和行数 ----------

def test_batch_file_starts_launcher_and_keeps_console_mode():
    raw = (ROOT / "start-nexus.bat").read_bytes()
    assert raw.isascii() and raw.count(b"\n") == raw.count(b"\r\n")
    background, console = raw.decode().split(":console\r\n")
    lines = background.splitlines()
    assert 'if /i "%~1"=="--console" goto console' in lines and b"NEXUS_DATA_DIR" not in raw  # 数据目录由代码决定
    assert [x for x in lines if x][-2:] == ['start "" ".venv\\Scripts\\pythonw.exe" -P -m nexus.tools.launch', "exit /b 0"]  # 启动后马上关闭
    assert "nexus.web" not in background
    assert '".venv\\Scripts\\python.exe" -P -m nexus.web --project "%~dp0."' in console and "--launched" not in console
    assert "http://" not in console  # 不带登录码的地址打开也只是登录页（T-134）：链接由看板显示在窗口里


def test_log_cleaner_removes_login_secrets(nexus_data):
    """看板和 launch.py 都不会把它们写出来；万一出现在报错里，写日志前也会去掉（T-134）。"""
    key, code = auth.owner_key(nexus_data), auth.link(nexus_data, 1).partition("#")[2]
    text = launch.cleaner()(f"密钥 {key} 登录码 {code} 结束\n".encode()).decode()
    assert text == "密钥 nxk_*** 登录码 nxc_*** 结束\n"


def test_line_budgets():
    size = lambda module: len(Path(module.__file__).read_text(encoding="utf-8").splitlines())  # noqa: E731
    assert size(launch) <= 190 and size(attach) <= 330  # CONFIRMED.md「会话凭据」；attach.py 见「安装和首次使用向导」
    assert size(auth) <= 310 and size(web) <= 370 and size(hub) <= 375  # CONFIRMED.md「用 API 接入模型」；web.py、hub.py 见「安装和首次使用向导」
