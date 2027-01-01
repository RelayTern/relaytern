"""总入口（H1，docs/design/multi-project.md）：只在 Nexus 安装目录的看板（8765）里启用。为 projects.json 里每个已接入的项目
拉起一个看板子进程（只监听 127.0.0.1，端口由总入口分配），把 /p/<名称>/<路径> 转发给它；不接受请求里传来的地址或端口。
不提供停止子项目、改清单的入口；「启动」只对已停止的项目可用，接入见 nexus/setup.py。总入口退出时子进程和它们调起的 agent 一并结束；由 launch.py 启动时，人可以在页面上重启或关闭总入口（T-103）。"""

import asyncio
import atexit
import ctypes
import hashlib
import html
import http.client
import os
import re
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, suppress
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse

from nexus import config, doctor, lang, projects
from nexus.auto.scheduler import _lock
from nexus.chat.agents import Calls
from nexus.db import NexusError, now
from nexus.gitops import Git

WINDOWS = os.name == "nt"
if WINDOWS:
    from nexus.chat.agents import _k32, _Limits, _ntdll  # 和群聊同一套 Job Object 声明

INSTALL = Path(__file__).resolve().parents[1]  # 子进程的工作目录；启动命令带 -P，不从工作目录导入
MAX_BODY, OCCUPIED, RESTART, LEAVE_SEC = 64 * 1024 * 1024, 3, 10, 60.0  # 请求体上限；nexus.web 的退出码：拿不到看板锁、重启看板（关闭是 0）；重启或关闭时收尾最多等多久
READY_SEC, CHECK_SEC, STOP_SEC, ATTEMPTS, TAIL, POLL_SEC, UPSTREAM_SEC = 30.0, 10.0, 10.0, 3, 20, 0.5, 600.0
HOP = frozenset("connection keep-alive proxy-authenticate proxy-authorization proxy-connection te trailer trailers transfer-encoding upgrade".split())
LABELS = {"starting": "启动中", "running": "运行中", "stopped": "已停止", "unattached": "未接入", "missing": "目录不存在", "conflict": "名称冲突", "occupied": "已有独立看板在运行"}


def _key(path: Path) -> str:
    return str(Path(path).resolve()).casefold()


def board_lock(data: Path, project: Path):  # 一个项目只有一个看板：拿到返回打开的锁文件（进程退出时释放），否则 None
    key = hashlib.sha256(str(Path(project).resolve()).lower().encode()).hexdigest()[:16]
    return _lock(Path(data) / "boards" / f"{key}.lock")


def attached(path: Path) -> bool:  # 已接入。和 attach 一样，必须是 Git 工作树的根目录（只有一个空的 .git、或在别的仓库里的子目录都不算）
    with suppress(NexusError, OSError):
        return (path / ".mcp.json").is_file() and (path / ".nexus").is_dir() and _key(Path(Git(path)._text("rev-parse", "--show-toplevel").strip())) == _key(path)
    return False


def _probe(port: int, deadline: float) -> bool:  # 只在截止前的剩余时间内等（连接最多 0.5 秒），截止后才到的 200 不算
    with suppress(OSError, ValueError, http.client.HTTPException), closing(http.client.HTTPConnection("127.0.0.1", port)) as conn:
        conn.timeout = min(0.5, max(0.01, deadline - time.monotonic()))
        conn.connect()
        conn.sock.settimeout(deadline - time.monotonic())  # 已经过了截止时间：ValueError / 非阻塞读失败，都算没就绪
        conn.request("GET", "/api/ping")  # 不用登录（T-134）
        return conn.getresponse().status == 200 and time.monotonic() < deadline
    return False


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def _down(name: str, reason: str) -> HTMLResponse:  # 浏览器打开未运行项目的页面：中英文说明（T-152）和返回总入口的链接，不引用外部地址
    n, r, e = map(html.escape, (name, reason, lang.translate(reason)))
    return HTMLResponse(f'<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>项目 {n} 的后台未运行</title></head><body>'
                        f'<h1>项目 {n} 的后台未运行</h1><p>原因：{r}</p><p><a href="/#projects">返回总入口</a></p><template><h1>Project {n} is not running</h1><p>Reason: {e}</p><p><a href="/#projects">Back to the main board</a></p></template>{lang.PICK}</body></html>', status_code=503)


class Child:
    def __init__(self, name: str, path: Path, status: str, reason: str = ""):
        self.name, self.path, self.status, self.reason = name, path, status, reason
        self.proc, self.job, self.port, self.log, self.made, self.tail, self.args = None, None, None, None, 0, [], []  # made：启动时的 projects.made_id；tail：已停止时的日志最后 TAIL 行；args：启动命令后面多带的参数

    def view(self) -> dict:
        return {"name": self.name, "path": str(self.path), "status": self.status, "label": LABELS[self.status], "reason": self.reason,
                **({"attach": f'python -m nexus.tools.attach "{self.path}"'} if self.status == "unattached" else {}),
                **({"log": self.tail} if self.status == "stopped" else {})}


class Upstream(http.client.HTTPConnection):  # 到子进程的一次请求；abort() 可从事件循环调用：shutdown 套接字，线程里阻塞的读取立即返回
    def connect(self) -> None:
        super().connect()
        self.auto_open, self.raw = 0, self.sock  # 响应接管连接后 self.sock 会被清空，这里留一份；断开后不再自动重连

    def abort(self) -> None:
        self.auto_open = 0
        with suppress(OSError, AttributeError):
            self.raw.shutdown(socket.SHUT_RDWR)
        self.close()

    def send_all(self, method: str, target: str, headers: list, body: bytes) -> http.client.HTTPResponse:
        self.putrequest(method, target, skip_host=True, skip_accept_encoding=True)
        for k, v in headers:
            self.putheader(k, v)
        self.endheaders(body or None)
        return self.getresponse()


class Hub:
    def __init__(self, data: Path, home: Path, port: int, command=None):
        self.data, self.home, self.port = Path(data), Path(home), port
        self.command = command or (lambda path, p: [sys.executable, "-P", "-m", "nexus.web", "--project", str(path), "--port", str(p)])
        self.lock, self.closed = threading.Lock(), threading.Event()
        self.children, self.error, self.server, self.code, self.boot = [], "", None, 1, f"{time.time_ns():x}"  # error：projects.json 读不了时的原因；server：由 launch.py 启动时才有；code：退出码，没人点就停了算出错；boot：页面据此认出新进程
        self.pool = ThreadPoolExecutor(64, thread_name_prefix="nexus-hub")

    def scan(self) -> list[Child]:  # 跳过安装目录本身、重复登记的同一路径和不可用的条目；名称重复的都标「名称冲突」，都不启动
        try:
            entries = projects.registry(self.data)
        except NexusError as e:
            self.error = str(e)
            return []
        found, seen = [], {_key(self.home)}
        for entry in entries:
            path = projects.path_of(entry)
            if path is None or _key(path) in seen:
                continue
            seen.add(_key(path))
            label = entry.get("name") if isinstance(entry, dict) else None
            name = projects.board_name(path, label)
            found.append(Child(name, path, "missing", "目录不存在：恢复或重新建好以后会自动启动，也可以检查数据目录的 projects.json") if not path.is_dir()
                         else Child(name, path, "starting") if attached(path)
                         else Child(name, path, "unattached", "还没有接入 RelayTern（不是 Git 仓库根目录，或缺少 .mcp.json、.nexus/）：点「添加项目」接入，或者用下面的命令接入，稍后会自动启动"))
            found[-1].args = ["--name", name] if isinstance(entry, dict) and "template" not in entry else []  # 在看板上接入和新建的：插件按登记的名称命名，子看板给出的 Antigravity 服务名要和它一致
        for c in found:
            if (n := [d.name for d in found].count(c.name)) > 1:
                c.status, c.reason = "conflict", f"有 {n} 个项目都叫 {c.name}，都不启动：请在 projects.json 里改名后重启总入口"
        return found

    def find(self, name: str) -> Child | None:
        return next((c for c in self.children if c.name == name), None)

    def listing(self) -> dict:
        with self.lock:
            return {"hub": {"name": config.project_slug(self.home), "path": str(self.home)}, "projects": [c.view() for c in self.children], "error": self.error, "launched": self.server is not None, "boot": self.boot}

    def start_all(self) -> None:
        with self.lock:
            self.children = self.scan()
        for child in [c for c in self.children if c.status == "starting"]:
            threading.Thread(target=self._launch, args=(child,), daemon=True, name=f"hub-{child.name}").start()
        threading.Thread(target=self._watch, daemon=True, name="hub-watch").start()

    def start(self, name: str):  # 返回 dict 或错误的 JSONResponse（不写返回注解，免得 FastAPI 把它当成响应模型）
        with self.lock:
            if (child := self.find(name)) is None:
                return _error(404, f"没有名为 {name} 的项目。")
            if child.status != "stopped" or self.closed.is_set():
                return _error(409, f"项目 {name} 现在是「{LABELS[child.status]}」，只有已停止的项目可以启动。")
            child.status, child.reason, child.tail = "starting", "", []
        threading.Thread(target=self._launch, args=(child,), daemon=True, name=f"hub-{child.name}").start()
        return child.view()

    def add(self, path: Path) -> dict:  # 刚在看板上接入并登记的项目：加进列表并启动，不用重启总入口
        if (child := next((c for c in self.scan() if _key(c.path) == _key(path)), None)) is None:
            raise NexusError(self.error or "登记表里没有刚接入的项目，请重启总入口再看。")
        with self.lock:
            self.children = [c for c in self.children if _key(c.path) != _key(path)] + [child]
        if child.status == "starting":
            threading.Thread(target=self._launch, args=(child,), daemon=True, name=f"hub-{child.name}").start()
        return child.view()

    def _set(self, child: Child, status: str, reason: str = "") -> None:
        tail = []
        if status == "stopped" and child.log:
            with suppress(OSError):
                tail = child.log.read_bytes()[-65536:].decode("utf-8", "replace").splitlines()[-TAIL:]
        with self.lock:
            child.status, child.reason, child.tail = status, reason, tail

    def _launch(self, child: Child) -> None:  # READY_SEC 秒内 GET /api/ping 返回 200 才算运行中；进程先退出就换一个端口重试
        for _ in range(ATTEMPTS):
            if self.closed.is_set():
                return
            with socket.create_server(("127.0.0.1", 0)) as s:  # 空闲端口：绑定 127.0.0.1:0 拿到端口后关闭
                port = s.getsockname()[1]
            try:
                self._spawn(child, port)
            except OSError as e:
                return self._set(child, "stopped", f"无法启动看板子进程：{e}")
            deadline = time.monotonic() + READY_SEC
            while child.proc.poll() is None and time.monotonic() < deadline and not self.closed.is_set():
                if _probe(child.port, deadline):
                    return self._set(child, "running")
                time.sleep(0.2)
            code = child.proc.poll()
            self._kill(child)
            if code is None:
                return self._set(child, "stopped", f"{READY_SEC:g} 秒内没有就绪，已结束（退出码 {child.proc.poll()}）")
            if code == OCCUPIED:
                return self._set(child, "occupied", "这个项目已有独立看板在运行：请关掉它（例如双击启动的 start-nexus.bat 窗口），关掉后这里变成「已停止」，再点「启动」")
        self._set(child, "stopped", f"启动失败（退出码 {code}），已换端口重试 {ATTEMPTS} 次")

    def _spawn(self, child: Child, port: int) -> None:
        log = self.data / "hub" / f"{child.name}.log"
        log.parent.mkdir(parents=True, exist_ok=True)
        with suppress(FileNotFoundError):
            log.replace(log.with_name(log.name + ".1"))  # 上一份日志改名保留
        env = {k: v for k, v in os.environ.items() if k.upper() != "NEXUS_DB"}  # 每个项目用自己的任务库，不继承总入口的 NEXUS_DB
        with open(log, "wb") as out:
            kw = {"cwd": INSTALL, "env": env, "stdin": subprocess.DEVNULL, "stdout": out, "stderr": subprocess.STDOUT}
            if not WINDOWS:
                proc, job = subprocess.Popen(self.command(child.path, port) + child.args, start_new_session=True, **kw), None
            else:  # 挂起启动、放进自己的 Job Object 后再恢复：后代从一开始就在 job 里，总入口退出时整棵树都结束
                proc = subprocess.Popen(self.command(child.path, port) + child.args, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | 0x4, **kw)
                job, limits = _k32.CreateJobObjectW(None, None), _Limits()
                limits.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        child.proc, child.job, child.port, child.log, child.made = proc, job, port, log, projects.made_id(child.path)
        if WINDOWS and not (job and _k32.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
                            and _k32.AssignProcessToJobObject(job, int(proc._handle)) and _ntdll.NtResumeProcess(int(proc._handle)) == 0):
            proc.kill()
            self._kill(child)
            raise OSError("Job Object 设置失败，为避免留下孤儿进程没有启动")

    def _kill(self, child: Child, deadline: float = 0.0) -> None:  # 结束子进程和所有后代（进程已经退出时也要做：它调起的 agent 可能还在）
        proc, job, child.job = child.proc, child.job, None
        if job:
            _k32.TerminateJobObject(job, 1)
            _k32.CloseHandle(job)
        elif proc and not WINDOWS:
            with suppress(subprocess.TimeoutExpired):
                proc.wait(max(0.0, deadline - time.monotonic()))  # 正常关停（close）：先限时等看板自己退出
            with suppress(OSError):
                os.killpg(proc.pid, 9)  # 再 SIGKILL 整个进程组（start_new_session：子进程是组长）
        if proc:
            with suppress(subprocess.TimeoutExpired):
                proc.wait(5)

    def _watch(self) -> None:
        while not self.closed.wait(CHECK_SEC):
            projects.adopt(self)  # 在项目看板的群聊里批准新建的（T-147），目录消失过、又在原处重新建好的（T-149）
            for child in list(self.children):
                if child.status == "running" and (code := child.proc.poll()) is not None:
                    self._kill(child)
                    self._set(child, "stopped", f"看板子进程已退出（退出码 {code}）")
                elif child.status == "occupied" and (held := board_lock(self.data, child.path)):  # 看板锁能拿到：独立看板已经关掉
                    held.close()
                    self._set(child, "stopped", "独立看板已经关掉，可以点「启动」")

    def leave(self, code: int):  # 重启或关闭看板：走正常退出流程，收尾卡住就强制退出，剩下的进程由 launch.py 的 job 结束
        if self.server is None:
            return _error(409, "这个看板不是由 launch.py 在后台启动的，不能在页面上重启或关闭。")
        if not self.server.should_exit:
            self.code, self.server.should_exit = code, True
            threading.Thread(target=lambda: time.sleep(LEAVE_SEC) or os._exit(code), daemon=True).start()
        return {"boot": self.boot}

    def close(self) -> None:  # 非 Windows：先 SIGTERM 让看板走正常退出（它会结束自己调起的 agent，agent 不在它的进程组里），限时等待后再清理进程组
        self.closed.set()
        for child in [] if WINDOWS else [c for c in self.children if c.proc]:
            child.proc.terminate()
        deadline = time.monotonic() + STOP_SEC
        for child in list(self.children):
            self._kill(child, deadline)
        self.pool.shutdown(wait=False, cancel_futures=True)

    async def _call(self, request: Request, up: Upstream, fn, *args):  # 同步读写放进线程池；等待期间浏览器断开或被取消就关掉上游
        fut = asyncio.get_running_loop().run_in_executor(self.pool, fn, *args)
        try:
            while not (await asyncio.wait({fut}, timeout=POLL_SEC))[0]:
                if await request.is_disconnected():
                    raise ConnectionAbortedError("浏览器已断开")
        except BaseException:
            up.abort()
            fut.add_done_callback(lambda f: up.abort() or f.cancelled() or f.exception())  # 取走线程里的异常，免得被记成「从未取回」
            raise
        return fut.result()

    async def __call__(self, scope, receive, send) -> None:  # /p/<名称>/<路径> 的 ASGI 端点：Starlette 不限制方法，所有 HTTP 方法原样转发
        await (await self.proxy(Request(scope, receive, send), **scope["path_params"]))(scope, receive, send)

    def slash(self, request: Request, name: str):  # /p/<名称> 补上末尾的斜杠（页面按 /p/<名称>/ 算项目前缀）；名称只认小写字母、数字和 -
        if not re.fullmatch(r"[a-z0-9-]+", name):
            return _error(404, "没有这个项目。")
        return RedirectResponse(f"/p/{name}/" + (f"?{request.url.query}" if request.url.query else ""), status_code=307)

    async def proxy(self, request: Request, name: str, path: str):
        raw = (request.scope.get("raw_path") or request.url.path.encode()).decode("latin-1")
        rest = raw.split("/", 3)[3] if raw.count("/") >= 3 else ""  # 原样转发编码过的路径
        if any(".." in p.split("/") or "\\" in p or "://" in p or p.startswith("/") or not p.isprintable() for p in (path, rest)):
            return _error(400, "路径不合法（不能含有 ..、反斜杠、:// 或以 // 开头）。")
        if (child := self.find(name)) is None:
            return _error(404, f"没有名为 {name} 的项目。")
        if (port := child.port) is None or child.status != "running":  # 浏览器打开页面给 HTML，接口请求仍给 JSON
            if "text/html" in request.headers.get("accept", "").lower():
                return _down(name, LABELS[child.status] + (f"：{child.reason}" if child.reason else ""))
            return _error(503, f"项目 {name} 的后台没有在运行（{LABELS[child.status]}）" + (f"：{child.reason}" if child.reason else ""))
        body = bytearray()
        async for chunk in request.stream():  # 有没有 Content-Length 都按实际读到的大小判断
            body += chunk
            if len(body) > MAX_BODY:
                return _error(413, f"请求体太大（上限 {MAX_BODY // 1048576} MB）。")
        drop = HOP | {"host", "content-length"} | {t.strip().lower() for t in request.headers.get("connection", "").split(",")}
        ours, theirs = {f"http://127.0.0.1:{self.port}", f"http://localhost:{self.port}"}, f"http://127.0.0.1:{port}".encode()
        headers = [(b"Host", f"127.0.0.1:{port}".encode())] + [(k, theirs if k.lower() == b"origin" and v.decode("latin-1").lower() in ours else v)
                                                              for k, v in request.headers.raw if k.decode("latin-1").lower() not in drop]
        headers += [(b"Content-Length", str(len(body)).encode())] if body or request.method in ("POST", "PUT", "PATCH") else []
        up, query = Upstream("127.0.0.1", port, timeout=UPSTREAM_SEC), request.scope.get("query_string", b"").decode("latin-1")
        try:
            resp = await self._call(request, up, up.send_all, request.method, "/" + rest + (f"?{query}" if query else ""), headers, bytes(body))
        except (OSError, http.client.HTTPException, ValueError) as e:
            up.abort()
            return _error(502, f"项目 {name} 的后台没有响应：{e}")
        hop = HOP | {"date", "server"} | {t.strip().lower() for t in (resp.getheader("connection") or "").split(",")}  # uvicorn 自己会加 date、server
        async def stream():
            try:
                with suppress(OSError, http.client.HTTPException):
                    while chunk := await self._call(request, up, resp.read1, 65536):  # 边读边发：SSE、图片、日志不等到读完
                        yield chunk
            finally:
                up.abort()
        response = StreamingResponse(stream(), status_code=resp.status)
        response.raw_headers = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in resp.getheaders() if k.lower() not in hop]
        return response


class Check:
    """设置页的「环境检查」（T-145）：在后台线程里运行 doctor.inspect()，同一时间只运行一次，结果只放在内存里。只装在总入口上，所有项目的页面共用这一份。"""

    def __init__(self):
        self.lock, self.thread, self.result = threading.Lock(), None, None  # thread：正在检查时才有
        self.calls = Calls(self.lock)

    def state(self) -> dict:
        with self.lock:
            return {"running": self.thread is not None, "result": self.result}

    def start(self) -> dict:  # 正在检查时再点：不另外启动，照常返回现在的状态
        with self.lock:
            if self.thread is None and self.calls.gen == 0:  # 代次只在关闭看板时变，变了就不再启动任何程序
                (thread := threading.Thread(target=self._work, daemon=True, name="hub-doctor")).start()
                self.thread, self.result = thread, None
        return self.state()

    def _work(self) -> None:
        plain, doctor.starter = doctor.starter, lambda make: self.calls.start(str(threading.get_ident()), make, 0)
        try:
            result = doctor.inspect()
        except Exception as e:  # 每一项自己的错误 doctor 已经处理，这里是线程都起不来这类情况
            result = {"ok": False, "text": f"检查没有做完（{type(e).__name__}），请再试一次。", "items": []}
        finally:
            doctor.starter = plain
        with self.lock:
            self.calls.trees.clear()  # 这次启动的程序都已经结束，不留着它们的记录
            self.thread, self.result = None, {**result, "at": now()}

    def close(self) -> None:
        with self.lock:
            thread, _ = self.thread, self.calls.cancel()
        if thread:
            thread.join(STOP_SEC)


def mount(app: FastAPI, data: Path, home: Path, port: int, command=None) -> Hub:  # 退出时结束子进程：on_shutdown，兜底 atexit 和 job 句柄
    hub, check = Hub(data, home, port, command), Check()
    app.get("/api/hub/projects")(hub.listing)
    app.post("/api/hub/projects/{name}/start")(hub.start)
    app.post("/api/hub/restart")(lambda: hub.leave(RESTART))
    app.post("/api/hub/stop")(lambda: hub.leave(0))
    app.get("/api/hub/doctor")(check.state)
    app.post("/api/hub/doctor")(check.start)
    app.get("/p/{name}")(hub.slash)
    app.router.add_route("/p/{name}/{path:path}", hub)  # 端点不是函数：Starlette 不限方法（TRACE、PROPFIND 等也转发）
    app.router.on_startup.append(hub.start_all)
    app.router.on_shutdown += [check.close, hub.close]
    atexit.register(hub.close)
    return hub
