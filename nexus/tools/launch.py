"""在后台启动看板并守着它（T-103）。start-nexus.bat 用 .venv 的 pythonw.exe 运行本文件，所以自己没有窗口；看板用「不显示窗口」的方式启动，
它调起的 git、CLI、测试和代管的子看板共用这个看不见的控制台，也不弹窗口。看板的输出去掉环境变量原值和令牌后写到 <数据目录>/board.log。
页面上点「重启看板」时看板以 hub.RESTART 退出，这里再启动一次；点「关闭看板」时以 0 退出，这里跟着结束。
启动失败或中途崩溃时弹框写明原因，不自动重启。弹框在中文系统上用中文，其他用英文；日志一律是中文。
nexus 的其他模块（除了 lang.py）在 run() 里才导入：它们坏了也能弹框说明。"""

import ctypes
import http.client
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from contextlib import closing, suppress
from pathlib import Path

from nexus.lang import say  # 只导入标准库

INSTALL = Path(__file__).resolve().parents[2]
WINDOWS = os.name == "nt"
LOG, LIMIT, TAIL, MARK = "board.log", 5 * 1024 * 1024, 12, "--- "  # 超过 LIMIT 时改名为 board.log.1；提示框里写最近一次启动（MARK 开头的行）以后的最后 TAIL 行
READY_SEC, OTHER_SEC, POLL_SEC = 90.0, 10.0, 0.3  # 等看板就绪；看板锁被占时，等那个看板响应；多久看一次


class Failed(Exception):
    """要弹框告诉人的原因。"""


def alert(text: str) -> None:
    if not WINDOWS:
        return print(text, file=sys.stderr)
    ctypes.windll.user32.MessageBoxW(None, text, say("RelayTern 看板"), 0x10 | 0x10000 | 0x40000)  # 错误图标、带到前台、置顶


def cleaner():
    """返回写日志前用的清理函数：环境变量的原值换成 %变量名%；「变量名=」后面的内容、网址里的用户信息和常见格式的令牌换成 ***。"""
    names = {form.encode(code, "backslashreplace"): name.encode("utf-8", "replace") for name, value in os.environ.items()
             for part in map(str.strip, (value, *value.splitlines()))  # 多行的值写出来会分成几行
             for form in (part, repr(part)[1:-1], os.path.normpath(part))  # 报错里会出现的写法：原样、带转义、整理过的路径
             for code in ("utf-8", "ascii", "mbcs" if WINDOWS else "utf-8")}  # 看板设好 UTF-8 之前的报错用系统编码
    known = re.compile(b"|".join(re.escape(v) for v in sorted(names, key=len, reverse=True) if len(v) > 3))  # 更短的只在变量名后面去掉
    rest = re.compile(rb"""(\b(?:%s)=)(?:'[^']*'|"[^"]*"|\S+)|(://)[^/@\s]+(?=@)|(\b(?:gh[pousr]_|github_pat_|nx[ck]_|sk-|Bearer ))[\w.-]{16,}"""
                      % b"|".join(map(re.escape, {*names.values()})))
    return lambda data: rest.sub(rb"\1\2\3***", known.sub(lambda m: b"%" + names[m[0]] + b"%", data))


class Log:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path, self.out, self.clean = path, open(path, "ab", buffering=0), cleaner()

    def write(self, data: bytes) -> None:  # data 是完整的行：拆开的值认不出来
        with suppress(OSError, ValueError):  # 写不了日志时照样读走看板的输出，不让它堵住
            if self.out.tell() + len(data := self.clean(data)) > LIMIT:
                self.out.close()
                with suppress(OSError):  # 正被别的程序打开、改不了名：接着写同一个文件
                    self.path.replace(self.path.with_name(LOG + ".1"))
                self.out = open(self.path, "ab", buffering=0)
            self.out.write(data)

    def mark(self, text: str) -> None:
        self.write(f"{MARK}{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n".encode())


def tail(path: Path) -> str:
    try:
        text = "\n" + path.read_bytes()[-65536:].decode("utf-8", "replace").replace("\r\n", "\n")
    except OSError:
        return "（没有日志）"
    return "\n".join(line[:300] for line in text.rsplit("\n" + MARK, 1)[-1].splitlines()[-TAIL:])


def answers(project: Path, port: int) -> bool:  # 这个端口上是不是本项目的看板，而且能访问
    with suppress(Exception), closing(http.client.HTTPConnection("127.0.0.1", port, timeout=0.5)) as conn:  # 别的程序什么都可能回
        from nexus import auth
        conn.connect()
        conn.sock.settimeout(5)
        conn.request("GET", auth.PING)  # 不用登录（T-134）
        return json.loads(conn.getresponse().read())["project"] == auth.project_id(project)
    return False


def wait_answer(project: Path, port: int, seconds: float, gone=lambda: False) -> bool:
    deadline = time.monotonic() + seconds
    while (waiting := not gone() and time.monotonic() < deadline) and not answers(project, port):
        time.sleep(POLL_SEC)
    return waiting  # 还没到时间、进程也还在就停下了：看板有响应


def spawn(command: list[str], log: Log):
    """启动看板，返回进程和收尾函数（结束它和所有后代，等日志写完）。本进程被强制结束时 Windows 会关闭 job 句柄，看板一起结束。"""
    flags = subprocess.CREATE_NO_WINDOW | 0x4 if WINDOWS else 0  # Windows：挂起启动，放进 job 后再恢复；其他系统：自己一个进程组
    proc = subprocess.Popen(command, cwd=INSTALL, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            creationflags=flags, start_new_session=True)
    if WINDOWS:
        from nexus.hub import _k32, _Limits, _ntdll
        job, limits = _k32.CreateJobObjectW(None, None), _Limits()
        limits.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not (job and _k32.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
                and _k32.AssignProcessToJobObject(job, int(proc._handle)) and _ntdll.NtResumeProcess(int(proc._handle)) == 0):
            proc.kill()
            raise Failed("Job Object 设置失败，为避免留下残留进程没有启动看板")

    def stop() -> None:
        with suppress(OSError):
            _k32.CloseHandle(job) if WINDOWS else os.killpg(proc.pid, 9)  # 关掉 job 句柄，里面的进程就全部结束
        proc.wait(10)
        reader.join(5)

    reader = threading.Thread(target=lambda: any(map(log.write, proc.stdout)), daemon=True)  # 逐行写到输出结束（write 没有返回值，any 不会提前停）
    reader.start()
    return proc, stop


def run(project: Path, port: int, data: Path, command: list[str]) -> None:
    """启动看板，一直守到它被关闭；看板已经在运行时只打开浏览器。需要人知道的问题抛 Failed。"""
    from nexus import auth, hub
    show, deadline = lambda: webbrowser.open(auth.link(data, port)), time.monotonic() + READY_SEC  # 每次打开都用本人密钥换一个新的登录码（T-134），不写日志
    while (lock := hub._lock(data / "launch.lock")) is None:  # 另一个 launch.py 正在启动、守着或关闭看板
        if wait_answer(project, port, POLL_SEC):
            return show()
        if time.monotonic() > deadline:
            raise Failed(f"另一个启动程序还在运行，但看板 {READY_SEC:g} 秒内没有响应。请在任务管理器里结束 pythonw.exe 后重试")
    with lock:
        if answers(project, port):  # 例如用 --console 开着的
            return show()
        log, first = Log(data / LOG), True
        log.mark(f"启动看板，端口 {port}")
        try:
            socket.create_server(("127.0.0.1", port)).close()
        except OSError as e:
            raise Failed(f"端口 {port} 已被占用：请关掉占用它的程序再启动（{e}）") from None
        while True:
            proc, stop = spawn(command, log)
            try:
                ready = wait_answer(project, port, READY_SEC, lambda: proc.poll() is not None)
                if not ready and proc.poll() is None:
                    raise Failed(f"看板 {READY_SEC:g} 秒内没有就绪，已结束")
                if ready and first:
                    show()
                code = proc.wait()
            finally:
                stop()
            if code == 0:  # 只有点了「关闭看板」才是 0；机器忙时可能还没来得及确认就绪
                return log.mark("看板已关闭")
            if code == hub.OCCUPIED and wait_answer(project, port, OTHER_SEC):
                return show()
            if code != hub.RESTART:
                raise Failed(f"看板运行中意外退出（退出码 {code}），没有自动重启" if ready else f"看板启动失败（退出码 {code}）" if code != hub.OCCUPIED
                             else f"这个项目已有看板在运行，但不在端口 {port} 上，或者没有响应。请先关掉它")
            first = False
            log.mark("重启看板")


def main() -> None:
    data = Path(os.environ.get("NEXUS_DATA_DIR", "").strip() or INSTALL.parent / "NexusData")
    try:
        if not data.is_absolute():
            raise Failed(f"NEXUS_DATA_DIR 必须是绝对路径（当前是 {data}）")
        port = os.environ.get("NEXUS_WEB_PORT", "").strip() or "8765"
        python = Path(sys.executable).with_name("python.exe") if WINDOWS else sys.executable  # 控制台程序：子进程才有控制台可以共用
        return run(INSTALL, int(port), data, [str(python), "-P", "-m", "nexus.web", "--project", str(INSTALL), "--port", port, "--launched"])
    except Exception as e:  # 没有窗口可以显示错误：什么问题都要弹框
        reason = str(e) if isinstance(e, Failed) else "启动程序出错：\n" + traceback.format_exc(limit=-3)
    lines = "\n".join(map(say, tail(data / LOG).split("\n")))  # 认得出的逐行翻译
    alert(say(f"看板没有在运行。\n\n原因：{reason}\n\n日志最后几行：\n{lines}\n\n日志位置：{data / LOG}\n\n处理好以后再双击 start-nexus.bat。"))


if __name__ == "__main__":
    main()
