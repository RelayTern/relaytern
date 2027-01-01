"""以非交互模式调用 CLI，并解析回复文本和 token 用量（SPEC 第 12 节）。

prompt 默认通过 stdin（UTF-8）传入；命令参数里有 {prompt} 时改为参数传入（Antigravity 的 -p 不读 stdin），
此时目标不能是 .cmd/.bat（cmd.exe 会重新解释参数），并限制长度。超时或停止时结束整个进程树。
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable

from nexus import exe as lookup
from nexus.chat.config import Member, launch_command, number, readonly_problem
from nexus.exe import INSTALL

ARG_PROMPT_LIMIT = 24000  # Windows 命令行上限 32767 个字符，留出余量
EXIT_GRACE = 3.0  # 父进程退出后，后代还占着输出管道多久就结束进程树（秒）
REAP_SEC = 10.0  # 结束进程树后，回收进程和输出管道的上限（秒）
ENV_KEEP = frozenset({  # T-030：传给 agent CLI 的环境变量白名单（变量名大写比较）；令牌、密钥等其他变量一律不传
    # Windows 系统和用户目录
    "PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
    "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "COMMONPROGRAMFILES",
    "USERNAME", "USERDOMAIN", "COMPUTERNAME", "OS", "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS",
    "HOME", "TMPDIR",  # Git for Windows 读的用户主目录（.gitconfig）和临时目录
    "LANG", "LC_ALL", "PYTHONUTF8", "PYTHONIOENCODING",  # 编码
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY",  # 代理
    lookup.NO_CWD.upper(),  # 看板启动时设成 1：CLI 按裸名称启动程序时，Windows 也不搜当前目录
    # CLI 自己的配置目录（没设时 CLI 用默认位置；Antigravity 目前没有对应变量）；Claude Code 在 Windows 上找 git-bash 的路径
    "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_GIT_BASH_PATH", "CODEX_HOME",
    # nexus MCP 服务和 Claude 的 hook_guard 读的配置（不是密钥）：看板进程环境里设了这两个变量时原样带给 CLI。
    # 白名单只管看板到 CLI 这一跳：看板的 --db 只改它自己的配置、不进环境；CLI 再往 MCP 服务传哪些变量由各家配置决定。
    # NEXUS_PROJECT 不传：三家的 MCP 配置和 hook 都显式写了目标项目（nexus/tools/attach.py）
    "NEXUS_DB", "NEXUS_STALE_MIN",
})
API_KEYS, HIDDEN = ("ANTHROPIC_API_KEY", "CODEX_API_KEY", "ANTHROPIC_AUTH_TOKEN", "NEXUS_COMPAT_KEY"), "（密钥已隐藏）"  # 用 API 接入启动时放密钥的变量（nexus/api.py，T-141；compat.py，T-143）


def child_env(chat: bool) -> dict[str, str]:
    """agent CLI 的环境（群聊和自动流转都由 Tree 调用这里）：只保留看板进程里白名单 ENV_KEEP 中的变量（名字大小写不敏感）。
    NEXUS_CHAT 不在白名单里：只有群聊加上 NEXUS_CHAT=1，CLI 加载的 nexus MCP 服务据此拒绝所有改变状态的工具。
    gh 认的 GitHub 令牌也不在白名单里（T-024：只有看板调 gh）。"""
    env = {k: v for k, v in os.environ.items() if k.upper() in ENV_KEEP}
    return {**env, "NEXUS_CHAT": "1"} if chat else env


def hide(env: dict[str, str] | None, text):
    """去掉 text（str 或 bytes）里 env 带的 API 密钥原文，包括它在 JSON 字符串里的写法。没有用 API 接入时原样返回。"""
    for key in filter(None, ((env or {}).get(name) for name in API_KEYS)):
        for form in (key, json.dumps(key)[1:-1]):
            text = text.replace(form, HIDDEN) if isinstance(text, str) else text.replace(form.encode(), HIDDEN.encode())
    return text


def key_used(run: Callable[[str, str], object]) -> bool:
    """run(假密钥, 接口地址) 启动的 CLI 有没有把假密钥发到这个地址（T-141）。地址是本机的临时端口，一律回 401：不调用模型，不用真的密钥。"""
    fake, seen = f"nexus-{os.urandom(16).hex()}", []
    class Handler(BaseHTTPRequestHandler):
        log_message = lambda *_: None  # noqa: E731  不往看板的窗口里写
        def do_POST(self):
            seen.append(self.headers["Authorization"])
            self.send_error(401)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            run(fake, f"http://127.0.0.1:{server.server_port}/v1")
        finally:
            server.shutdown()
    return f"Bearer {fake}" in seen


class CliError(Exception):
    """CLI 调用失败；消息会作为系统消息发到群里。"""


@dataclass
class Result:
    text: str
    usage: dict | None
    duration_ms: int
    out: str = ""  # 完整的 stdout，从里面读实际的模型名（calls.actual，T-155）


if os.name == "nt":  # Job Object：后代自动入 job，父进程先退出也能整体结束；句柄关闭时 job 里的进程全部结束
    import ctypes
    from ctypes import wintypes

    class _Basic(ctypes.Structure):
        _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                    ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD)]

    class _Limits(ctypes.Structure):  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
        _fields_ = [("Basic", _Basic), ("Io", ctypes.c_uint64 * 6), ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t)]

    _H = wintypes.HANDLE
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.CreateJobObjectW.restype = _H
    _k32.SetInformationJobObject.argtypes = [_H, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    _k32.AssignProcessToJobObject.argtypes = [_H, _H]
    _k32.TerminateJobObject.argtypes = [_H, wintypes.UINT]
    _k32.CloseHandle.argtypes = [_H]
    _ntdll = ctypes.WinDLL("ntdll")
    _ntdll.NtResumeProcess.argtypes = [_H]
    _ntdll.NtResumeProcess.restype = ctypes.c_long


class Tree:
    """一次 CLI 调用的整个进程树。POSIX：新会话的进程组；Windows：挂起启动、放进 Job Object 后再恢复，
    保证后代从一开始就在控制范围内。kill() 返回清理失败的原因，成功返回 None。
    env：加在 child_env 上面的变量，给 Claude 的压缩窗口、沙箱（nexus/sandbox.py，T-121）、要在沙箱里跑测试的 Claude 实现方（T-123）和 API 接入（nexus/api.py，T-141）用，名字用大写；其他调用不传，环境不变。"""

    def __init__(self, argv: list[str], cwd: Path, stdin: int, chat: bool = True, env: dict[str, str] | None = None):
        self.lock, self.job, self.closed = threading.Lock(), None, False
        pipes = {"cwd": cwd, "stdin": stdin, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "env": child_env(chat) | (env or {})}
        if os.name != "nt":
            self.proc = subprocess.Popen(argv, start_new_session=True, **pipes)
            return
        suspended = 0x4  # CREATE_SUSPENDED
        self.proc = subprocess.Popen(argv, creationflags=subprocess.CREATE_NEW_PROCESS_GROUP | suspended, **pipes)
        try:
            self.job = _k32.CreateJobObjectW(None, None)
            limits = _Limits()
            limits.Basic.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            handle = int(self.proc._handle)
            if not (self.job and _k32.SetInformationJobObject(self.job, 9, ctypes.byref(limits), ctypes.sizeof(limits))
                    and _k32.AssignProcessToJobObject(self.job, handle)):
                raise OSError(f"Job Object 设置失败，错误码 {ctypes.get_last_error()}")
            if _ntdll.NtResumeProcess(handle) != 0:
                raise OSError("NtResumeProcess 失败")
        except OSError as e:
            self.proc.kill()
            self.close()
            try:
                self.proc.communicate(timeout=REAP_SEC)
            except subprocess.TimeoutExpired:
                pass
            raise CliError(f"无法建立进程树控制（{e}），为避免留下孤儿进程没有执行") from None

    def kill(self) -> str | None:
        with self.lock:
            if self.closed:
                return None
            if os.name == "nt":
                if self.job and _k32.TerminateJobObject(self.job, 1):
                    return None
                return f"TerminateJobObject 失败，错误码 {ctypes.get_last_error()}"
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass  # 整个进程组都已经退出
            except OSError as e:
                return f"killpg 失败：{e}"
            return None

    def close(self) -> None:
        """调用结束：结束还残留的后代（不留孤儿），释放 job 句柄。之后 kill() 不再生效。"""
        self.kill()
        with self.lock:
            if not self.closed and self.job:
                _k32.CloseHandle(self.job)
            self.closed = True


class Calls:
    """代次计数器和已启动、还没处理完的进程树（群聊和自动流转共用）。代次只增不减：cancel()（调用方持有 lock）加一并结束
    登记过的进程树，返回第一个清理失败的原因；start() 在 lock 内比较代次后才启动并登记，代次变了就不再启动。"""

    def __init__(self, lock):
        self.lock, self.gen, self.trees = lock, 0, {}

    def start(self, slot: str, make: Callable[[], Tree], gen: int) -> Tree:
        with self.lock:
            if gen != self.gen:
                raise CliError("本轮已停止，没有启动")
            tree = self.trees[slot] = make()
            return tree

    def cancel(self) -> str | None:
        self.gen += 1
        return next(filter(None, [t.kill() for t in list(self.trees.values())]), None)


def _communicate(tree: Tree, data: bytes | None, timeout: float) -> tuple[bytes, bytes]:
    """等输出。父进程已退出、后代仍占着输出管道超过 EXIT_GRACE 秒时结束进程树；总时长超过 timeout 抛 TimeoutExpired。"""
    proc, deadline, exited = tree.proc, time.monotonic() + timeout, None
    while True:
        try:
            return proc.communicate(data, timeout=min(0.2, max(deadline - time.monotonic(), 0.01)))
        except subprocess.TimeoutExpired:
            data = None  # 输入只在第一次传
        t = time.monotonic()
        if t >= deadline:
            raise subprocess.TimeoutExpired(proc.args, timeout)
        if proc.poll() is not None:
            exited = exited or t
            if t - exited >= EXIT_GRACE:
                tree.kill()


def _json_objects(out: str) -> list[dict]:
    try:
        data = json.loads(out)
        return data if isinstance(data, list) else [data]
    except json.JSONDecodeError:
        objs = []
        for line in out.splitlines():
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                objs.append(obj)
        return objs


def parse_output(fmt: str, out: str) -> tuple[str, dict | None]:
    """返回 (回复文本, 用量)；CLI 自己报告失败时抛 CliError。"""
    if fmt == "text":
        return out.strip(), None
    objs = [o for o in _json_objects(out) if isinstance(o, dict)]
    if fmt == "claude":
        res = next((o for o in reversed(objs) if o.get("type") == "result"), None)
        if res is None:
            raise CliError("没有拿到 Claude 的 JSON 结果")
        if res.get("is_error"):
            raise CliError(str(res.get("result") or res.get("subtype") or "Claude 返回错误"))
        u = res.get("usage") if isinstance(res.get("usage"), dict) else {}  # 用量逐项校验：不合格的记为空，不写入原值
        parts = [number(u.get(k, 0)) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")]
        usage = {"input_tokens": None if None in parts else number(sum(parts)), "output_tokens": number(u.get("output_tokens", 0)),
                 "cost_usd": number(res.get("total_cost_usd"), real=True)}
        return str(res.get("result") or ""), usage
    if fmt == "codex":
        texts, usage = [], None
        for o in objs:
            item = o["item"] if isinstance(o.get("item"), dict) else {}
            if o.get("type") == "item.completed" and item.get("type") == "agent_message":
                texts.append(item.get("text", ""))
            elif o.get("type") == "turn.completed":
                u = o["usage"] if isinstance(o.get("usage"), dict) else {}
                usage = {k: v for k, v in u.items() if number(v) is not None}
            elif o.get("type") in ("error", "turn.failed"):
                error = o["error"] if isinstance(o.get("error"), dict) else {}
                raise CliError(str(o.get("message") or error.get("message") or "Codex 返回错误"))
        return (texts[-1] if texts else ""), usage
    res = next((o for o in reversed(objs) if "response" in o or "status" in o), None)  # agy
    if res is None:
        raise CliError("没有拿到 Antigravity 的 JSON 结果")
    if res.get("status") not in (None, "SUCCESS"):
        raise CliError(f"Antigravity 返回状态 {res.get('status')}：{res.get('error') or res.get('response') or ''}")
    u = res["usage"] if isinstance(res.get("usage"), dict) else {}
    return str(res.get("response") or ""), {k: v for k, v in u.items() if number(v) is not None} or None


def locate(name: str, untrusted: tuple[Path, ...] = ()) -> tuple[str | None, str | None]:
    """解析裸名称，规则和返回值见 nexus.exe.locate；本模块的 INSTALL 之下同样不可信。"""
    return lookup.locate(name, (*untrusted, INSTALL))


def with_images(member: Member, argv: list[str], images: tuple[Path, ...]) -> list[str]:
    """把附件交给成员（路径已经过 files.Files.check 的专门校验，不走参数白名单）。arg：codex exec 官方的 --image=<文件>
    （codex exec --help：-i, --image <FILE>...），放在最后，后面没有可被它吞掉的取值；path：Claude 只加入这些图片所在的附件目录
    （每条消息一个）--add-dir=<目录>（claude --help：--add-dir <directories...>），用 Read 读图，限定了 --tools 时补上 Read。"""
    if not images or member.image == "none":
        return argv
    if member.image == "arg":
        return argv + [f"--image={p}" for p in images]
    if (i := next((i for i, a in enumerate(argv) if a.partition("=")[0] == "--tools"), None)) is not None:
        argv[i:i + 1] = ["--tools", "Read", *filter(None, [argv[i].partition("=")[2]])]
    return argv + [f"--add-dir={d}" for d in dict.fromkeys(p.parent for p in images)]


def invoke(member: Member, prompt: str, cwd: Path, start: Callable[[Callable[[], Tree]], Tree] = lambda make: make(),
           untrusted: tuple[Path, ...] = (), images: tuple[Path, ...] = (), env: dict[str, str] | None = None) -> Result:
    """start(make)：由调用方启动进程并登记（群聊在自己的锁里启动，已停止时抛 CliError，不再启动新调用）。
    untrusted：解析出的可执行文件不能位于其下的目录（群的工作目录 cwd 和 Nexus 安装目录总是算在内）。
    images：本轮交给成员的附件（触发消息和它引用的消息的图片，调用方已用 files.Files.check 校验过）。env：见 Tree；里面有 API 密钥时，tree.output、返回的内容和报错都先去掉它。"""
    if problem := readonly_problem(member.format, member.command, member.kind):  # 兜底：配置校验之外再查一次
        raise CliError(f"命令不符合只读要求（{problem}），拒绝执行")
    argv, timeout = with_images(member, list(launch_command(member)), images) + list(member.extra), member.timeout_sec
    exe, problem = locate(argv[0], (cwd, *untrusted))  # 兜底：启动时校验之外再查一次
    if problem:
        raise CliError(f"{problem}。拒绝执行")
    if exe is None:
        raise CliError(f"找不到命令 {argv[0]}；请确认已安装并在 PATH 中，或修改 .nexus/chat.toml 里的 command。")
    via_arg = any("{prompt}" in a for a in argv)
    if via_arg:
        if exe.lower().endswith((".cmd", ".bat")):
            raise CliError(f"{exe} 是批处理脚本，不能通过参数传 prompt（cmd.exe 会重新解释参数）；请改为 stdin 传入。")
        prompt = prompt if len(prompt) <= ARG_PROMPT_LIMIT else "（前文过长已截断）\n" + prompt[-ARG_PROMPT_LIMIT:]
    argv = [exe] + [a.replace("{prompt}", prompt) for a in argv[1:]]
    if member.command[0] == "claude":
        env = {**(env or {}), "CLAUDE_CODE_AUTO_COMPACT_WINDOW": str(member.compact_window)}
    begin = time.monotonic()
    tree = start(lambda: Tree(argv, cwd, subprocess.DEVNULL if via_arg else subprocess.PIPE,  # 自动流转（review / implement）
                              member.kind not in ("review", "implement"), *([env] if env else [])))  # 不带 NEXUS_CHAT；tree.output 是完整输出，自动流转写进日志
    try:
        out, err = tree.output = tuple(hide(env, x) for x in _communicate(tree, None if via_arg else prompt.encode("utf-8"), timeout))
    except subprocess.TimeoutExpired:
        problem = tree.kill()
        try:
            tree.output = tuple(hide(env, x) for x in tree.proc.communicate(timeout=REAP_SEC))
        except subprocess.TimeoutExpired:
            problem = problem or f"{REAP_SEC:g} 秒内没能回收进程和输出管道"
        raise CliError(f"超过 {timeout:g} 秒没有完成，已结束进程树"
                       + (f"；但清理失败：{problem}，可能有残留进程" if problem else "")) from None
    finally:
        tree.close()
    duration_ms = int((time.monotonic() - begin) * 1000)
    rc = tree.proc.returncode
    stdout, stderr = out.decode("utf-8", "replace"), err.decode("utf-8", "replace").strip()
    try:
        text, usage = parse_output(member.format, stdout)
    except CliError as e:
        why = hide(env, str(e))  # 解析 JSON 以后再去一次：原文里可能是别的转义写法
        raise CliError(why if rc == 0 else f"{why}（退出码 {rc}" + (f"：{stderr[-300:]}）" if stderr else "）")) from None
    if rc != 0:  # 输出看起来完整也不算成功：所有非 0 退出都是调用失败
        raise CliError(f"退出码 {rc}：{stderr[-300:] or stdout.strip()[-300:] or '无输出'}")
    if not text.strip():
        raise CliError(f"没有返回内容（{stderr[-300:] or '无输出'}）")
    return Result(hide(env, text.strip()), usage, duration_ms, stdout)
