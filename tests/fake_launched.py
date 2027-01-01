"""测试用的看板进程（tests/test_launch.py 让 launch.py 启动它）：python fake_launched.py <目录> <端口>。

行为由目录里的 fake-mode 文件决定：
- board：真正的 nexus.web，安装目录换成这个临时目录，端口是分到的空闲端口；代管的子看板换成 tests/fake_board.py，不查额度，不碰真正的看板。
- ok / console：只回答 /api/ping 的小服务（GET /exit/<码> 让它以那个退出码退出）。console 另外记下自己和各种子进程有没有控制台窗口。
- crash：打印几行后以退出码 5 退出，不监听端口。occupied：以退出码 3 退出。silent：一直不监听端口。
- leak：打印环境变量 T103_* 的原值，再由真正的 nexus.web 报出无效的配置后退出（查日志有没有清理）。
- closed：以退出码 0 退出，不监听端口（launch.py 还没确认就绪，人已经点了关闭）。
每次启动在 starts 里追加一行进程号。"""

import ctypes
import json
import os
import socket
import subprocess
import sys
import time
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from nexus import auth

for stream in (sys.stdout, sys.stderr):
    stream.reconfigure(encoding="utf-8")
home, port = Path(sys.argv[1]), int(sys.argv[2])
mode = (home / "fake-mode").read_text(encoding="utf-8").strip()
with (home / "starts").open("a", encoding="utf-8") as f:
    f.write(f"{os.getpid()}\n")
print(f"假看板 mode={mode}", flush=True)

# 子进程执行这段代码，写出：控制台窗口句柄（没有窗口是 0）和有没有控制台（没有时它再启动控制台程序会弹出新窗口）
WINDOW = """
import ctypes, sys
k32 = ctypes.WinDLL("kernel32")
k32.GetConsoleWindow.restype = ctypes.c_void_p
open(sys.argv[1], "w").write(f"{k32.GetConsoleWindow() or 0} {int(k32.GetConsoleCP() != 0)}")
"""


def windows() -> None:
    """和真正的看板一样启动各种子进程：git 那样直接启动、CLI 和测试用的 Tree、代管的子看板用的 Hub._spawn。"""
    from nexus import hub
    from nexus.chat import agents
    probe = lambda name: [sys.executable, "-c", WINDOW, str(home / f"window-{name}")]  # noqa: E731
    k32 = ctypes.WinDLL("kernel32")
    k32.GetConsoleWindow.restype = ctypes.c_void_p
    (home / "window-board").write_text(f"{k32.GetConsoleWindow() or 0} {int(k32.GetConsoleCP() != 0)}")
    subprocess.run(probe("git"), capture_output=True, check=True, timeout=30)
    tree = agents.Tree(probe("cli"), home, subprocess.DEVNULL)
    tree.proc.communicate(timeout=30)
    tree.close()
    h, child = hub.Hub(home / "data", home, port, command=lambda path, p: probe("child")), hub.Child("child", home, "starting")
    h._spawn(child, 1)
    child.proc.wait(30)
    h.close()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        raw = json.dumps({"nexus": True, "project": auth.project_id(home)}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)
        if self.path.startswith("/exit/"):
            print("收到退出请求", flush=True)
            # 等对方读完、断开再退出（T-116）：进程带着没关的连接退出时 Windows 会重置连接，电脑忙时对方还没读到回答就报错
            with suppress(OSError):
                self.connection.settimeout(5)
                self.connection.shutdown(socket.SHUT_WR)
                self.connection.recv(1)
            os._exit(int(self.path.rsplit("/", 1)[1]))


if mode == "crash":
    print("第一行\n启动失败：配置有误", flush=True)
    sys.exit(5)
if mode == "occupied":
    sys.exit(3)
if mode == "closed":
    sys.exit(0)
if mode == "silent":
    time.sleep(120)
if mode == "board":
    from nexus import hub, web
    from nexus.chat import routes
    routes.HOME = home  # 本目录就是安装目录：这个看板是总入口
    web.usage.Poller.start = lambda self: None  # 不调用真正的 CLI 查额度
    mount, fake = hub.mount, Path(__file__).with_name("fake_board.py")
    hub.mount = lambda *a: mount(*a, command=lambda path, p: [sys.executable, str(fake), str(path), str(p)])
    # 写明任务库：不管调用者的 NEXUS_DB 指向哪里，都只用临时目录里的
    web.main(["--project", str(home), "--db", str(home / "runtime" / "nexus.db"), "--port", str(port), *sys.argv[3:]])
    sys.exit()
if mode == "leak":  # 真正的 nexus.web 因为环境变量无效而启动失败，照实把原值写进报错；另外打印其他几种会带出原值的写法
    from nexus import web
    print("原样 " + os.environ["T103_TOKEN"], flush=True)
    print("分段 " + os.environ["T103_TOKEN"][:12], end="", flush=True)
    time.sleep(0.3)  # 一行分两次写出来
    print(os.environ["T103_TOKEN"][12:] + " 结束", flush=True)
    print(os.environ["T103_KEY"], flush=True)
    print({"path": os.environ["T103_PATH"]}, flush=True)
    sys.stdout.buffer.write(("系统编码 " + os.environ["T103_PATH"] + "\n").encode("mbcs" if os.name == "nt" else "utf-8"))
    sys.stdout.flush()
    print("https://someone:hunter2@example.com/x.git ghp_" + "Z9" * 12, flush=True)
    web.main(["--project", str(home), "--db", str(home / "runtime" / "nexus.db"), "--port", str(port)])
if mode == "console":
    windows()
ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
