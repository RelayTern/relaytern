"""测试用的假看板子进程（tests/test_hub.py 通过 Hub(command=...) 注入）：python fake_board.py <项目目录> <端口>。

行为由项目目录里的 fake-mode 文件决定：ok（默认）正常服务；slow 的 /api/ping 一直返回 503；late 的 /api/ping 3 秒后才返回 200；
exit1 / exit3 启动后立即以对应退出码退出；grandchild 正常服务，另外拉起一个长时间运行的孙进程；
agent（非 Windows）像真实看板调起 agent 那样在独立会话里拉起孙进程（不在看板的进程组里），收到 SIGTERM 时结束它、写 terminated 后退出。
每次启动在 starts 里追加一行，进程号写到 pid（孙进程写到 grandchild）。
"""

import json
import os
import signal
import socket
import subprocess
import sys
import time
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

for stream in (sys.stdout, sys.stderr):  # 和真实看板一样按 UTF-8 写日志；两个流写进同一个文件
    stream.reconfigure(encoding="utf-8")
project, port = Path(sys.argv[1]), int(sys.argv[2])
mode = (project / "fake-mode").read_text(encoding="utf-8").strip() if (project / "fake-mode").exists() else "ok"
with (project / "starts").open("a", encoding="utf-8") as f:
    f.write(f"{port}\n")
(project / "pid").write_text(str(os.getpid()), encoding="utf-8")
print(f"fake board {project.name} mode={mode} port={port}", flush=True)
if mode in ("exit1", "exit3"):
    print("这个项目已有看板在运行" if mode == "exit3" else "启动失败", flush=True)
    sys.exit(int(mode[-1]))
if mode == "grandchild":
    kid = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
    (project / "grandchild").write_text(str(kid.pid), encoding="utf-8")
if mode == "agent":
    agent = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], start_new_session=True)
    (project / "grandchild").write_text(str(agent.pid), encoding="utf-8")

    def terminated(*_):  # 看板正常退出（on_shutdown）时结束自己调起的 agent
        agent.kill()
        agent.wait(5)
        (project / "terminated").write_text("1", encoding="utf-8")
        os._exit(0)

    signal.signal(signal.SIGTERM, terminated)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status: int, data: dict, extra: dict | None = None) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Keep-Alive", "timeout=5")  # 逐跳头：总入口不能转给浏览器
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(raw)

    def handle_any(self) -> None:
        size = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(size) if size else b""
        if self.path == "/api/ping":
            if mode == "late":
                time.sleep(3)
            return self.reply(503 if mode == "slow" else 200, {"project": project.name})
        if self.path == "/sse":
            return self.sse()
        if self.path == "/exit":
            self.reply(200, {"bye": True})
            self.wfile.flush()
            print("收到 /exit，退出码 7", flush=True)
            with suppress(OSError):  # 等对方读完、断开再退出，原因见 fake_launched.py（T-116）
                self.connection.settimeout(5)
                self.connection.shutdown(socket.SHUT_WR)
                self.connection.recv(1)
            os._exit(7)
        self.reply(201 if self.command == "POST" else 200, {
            "method": self.command, "path": self.path, "headers": [[k, v] for k, v in self.headers.items()],
            "body": body.decode("utf-8", "replace"), "port": port}, {"X-Fake": "1", "Set-Cookie": "a=1"})

    def sse(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()  # HTTP/1.0、没有 Content-Length：读到连接关闭为止
        (project / "sse-started").write_text("1", encoding="utf-8")
        try:
            for i in range(300):
                self.wfile.write(f"data: {i}\n\n".encode())
                self.wfile.flush()
                time.sleep(0.1)
        except OSError:
            (project / "sse-closed").write_text("1", encoding="utf-8")

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = do_TRACE = do_PROPFIND = handle_any


ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
