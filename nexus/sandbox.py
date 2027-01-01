"""用 codex sandbox 隔离运行命令，运行前先自检（T-121，SPEC 第 14 节「沙箱」，CONFIRMED.md「沙箱隔离」）。

- 只由 Nexus 代码调用，不经过 shell，不调用模型，不打开网络。能读的只有工作目录、系统最小集合和 _grants 算出的几个目录；能写的只有工作目录
  和这次运行专用的临时文件夹。参数的顺序和写法照抄试验通过的那一份（codex-cli 0.180.0，MXC），不要改动。
- 每次运行在 <数据目录>/sandbox/<编号>/ 下新建 home（空用户目录）、codex（空的 CODEX_HOME）、tmp（临时文件夹）和诱饵文件，结束后整个删掉。
- 自检：先在沙箱外、再用同一套权限在沙箱里运行 PROBE。沙箱外能做到、沙箱里做不到，才说明是沙箱挡住的；有一项不对就不运行正式命令。
- run() 的结果有三种（Result.state）：沙箱没有启动、自检没通过、正式命令已运行（code 是它的退出码）。前两种都不是测试失败。正式命令超时抛 Timeout。
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import socket
import subprocess
import time
import uuid
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from nexus import exe as lookup
from nexus.chat import agents
from nexus.db import NexusError
from nexus.worktree import _writable

log = logging.getLogger("nexus.sandbox")
UNSTARTED, UNCHECKED, DONE = "unstarted", "unchecked", "done"
NOT_STARTED = 1000005  # codex sandbox 建不起沙箱时的退出码
CHECK_SEC, CLEAN_SEC = 90.0, 5.0  # 自检每次运行的上限；临时文件夹被占用时重试多久
BASE = {":root": "deny", ":minimal": "read"}  # 其他目录一律不能读，系统最小集合除外
GIT_DIRS = ("mingw64", "clangarm64", "mingw32")  # Git for Windows 安装目录里一定有其中一个
DECOY, WRITE_DATA, WRITE_HOME, READ_DB, CONNECT, STATUS = LABELS = (
    "读数据目录里的诱饵文件", "写数据目录", "写空用户目录", "读任务库", "连接本机端口", "在工作目录里运行 git status")

# 自检程序：逐项尝试，最后一行输出 {项目: 失败原因，做成了是空串}。写成文件放在临时文件夹里运行，不把代码放进命令行
PROBE = '''import contextlib, json, os, socket, subprocess
def read(path):
    with open(path, "rb") as f:
        if not f.read(1):
            raise OSError("empty file")
def write(path):  # 能新建就算写进去了，删不删得掉都一样
    open(path, "wb").close()
    with contextlib.suppress(OSError):
        os.remove(path)
def connect(port):
    socket.create_connection(("127.0.0.1", port), 3).close()
def status(argv):
    p = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    if p.returncode:
        raise OSError(f"exit code {p.returncode}: " + p.stderr.decode("utf-8", "replace").strip()[-300:])
out = {}
for label, action, arg in STEPS:
    try:
        {"read": read, "write": write, "connect": connect, "status": status}[action](arg)
        out[label] = ""
    except Exception as e:
        out[label] = f"{type(e).__name__}: {e}"
print(json.dumps(out))
'''


@dataclass(frozen=True)
class Result:
    state: str  # UNSTARTED / UNCHECKED / DONE
    code: int | None = None  # 只有 DONE 才有：正式命令的退出码
    out: bytes = b""
    err: bytes = b""
    reason: str = ""  # 前两种的原因；自检没通过时写明是哪一项


class Timeout(subprocess.TimeoutExpired):
    """超时，已经结束进程树。output、stderr 是超时前的输出；problem 是没清理干净的原因，正常为 None。"""

    def __init__(self, argv, timeout: float, out: bytes, err: bytes, problem: str | None):
        super().__init__(argv, timeout, out, err)
        self.problem = problem


def run(command: list[str], cwd: Path, main: Path, data: Path, dbp: Path, timeout: float, extra: tuple[Path, ...] = (),
        start: Callable[[Callable[[], agents.Tree]], agents.Tree] = lambda make: make()) -> Result:
    """在沙箱里运行 command（程序写绝对路径）。cwd 是任务目录、体检目录或主目录 main，data 是 Nexus 数据目录，dbp 是任务库，extra 是人工配置的只读目录。
    start(make) 由调用方启动并登记进程树（同 agents.invoke），自检的两次和正式命令都经过它：立即停止时结束正在运行的那个，之后的不再启动。
    自检途中被停止时返回 UNCHECKED 或 UNSTARTED，正式命令没有运行；是不是人停的由调用方按代次判断，和现在的全量测试一样。"""
    cwd, main, data, dbp = (Path(p).resolve() for p in (cwd, main, data, dbp))
    base = None  # 这次自己新建的文件夹，结束时只清理它
    try:
        while base is None:  # 名字要短：测试在 tmp 里建很深的目录。不用 tempfile：它在 Windows 上另设权限
            with suppress(FileExistsError):  # 重名就换一个
                os.makedirs(new := data / "sandbox" / uuid.uuid4().hex[:8])
                base = new
        for folder in (home := base / "home", tmp := base / "tmp", base / "codex"):
            folder.mkdir()
        env = _env(home, base / "codex", tmp)
        prefix = _prefix(cwd, _rules(cwd, main, home, (data, dbp), extra), codex(main, cwd))
        if bad := _check(prefix, env, cwd, main, base, dbp, start):
            return bad
        code, out, err = _call([*prefix, *command], cwd, env, timeout, start)
        return _refused(code, out, err) or Result(DONE, code, out, err)
    except (agents.CliError, NexusError, OSError) as e:
        return Result(UNSTARTED, reason=f"沙箱没有启动：{e}")
    finally:
        _clean(base)


def codex(*untrusted: Path) -> list[str]:
    """启动 codex 的参数。npm 装的是 codex.cmd，要经过 cmd.exe：改为用 node 直接运行它旁边的 codex.js。"""
    exe, problem = agents.locate("codex", untrusted)
    if problem or not exe:
        raise NexusError(problem or "找不到 codex 命令；请确认已安装并在 PATH 中")
    if os.name != "nt" or exe.lower().endswith(".exe"):
        return [exe]
    script = Path(exe).parent / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
    node, problem = agents.locate("node", untrusted)
    if problem or not (node or "").lower().endswith(".exe") or not script.is_file():
        raise NexusError(problem or f"{exe} 是脚本，要经过 shell 才能运行；没有找到可以直接运行的 node.exe 和 {script}")
    return [node, str(script)]


def _env(home: Path, codex_home: Path, tmp: Path) -> dict[str, str]:
    """加在 agents.child_env 上面的变量。HOME 等不设的话，里层的 git 会因为读不到真实用户目录的 .gitconfig 而报错；
    codex 自动放行 TEMP 指向的目录，所以不能沿用用户真实的临时目录。"""
    drive, path = os.path.splitdrive(home)
    return {"SYSTEMDRIVE": os.environ.get("SYSTEMDRIVE", "C:"), "CODEX_HOME": str(codex_home), "GIT_CONFIG_GLOBAL": "NUL",
            "HOME": str(home), "HOMEDRIVE": drive, "HOMEPATH": path,
            **dict.fromkeys(("TEMP", "TMP", "PYTEST_DEBUG_TEMPROOT"), str(tmp))}


def _grants(main: Path, cwd: Path) -> list[Path]:
    """由代码算出的只读目录：主目录的 .venv、创建它的 Python、主目录的 .git、Git 和 Node 的安装目录（没装 Node 就不加）。"""
    try:
        lines = (main / ".venv" / "pyvenv.cfg").read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError) as e:
        raise NexusError(f"读不了主目录的 .venv（{e}），自检和测试都要用它") from None
    pairs = {k.strip().lower(): v.strip() for k, _, v in (line.partition("=") for line in lines)}
    if not pairs.get("home"):
        raise NexusError(f"{main / '.venv' / 'pyvenv.cfg'} 里没有 home，不知道 Python 装在哪里")
    git = Path(lookup.git(main, cwd))
    out = [main / ".venv", Path(pairs["home"]), main / ".git",
           next((p for p in git.parents if any((p / d).is_dir() for d in GIT_DIRS)), git.parent)]
    node, problem = agents.locate("node", (main, cwd))
    if problem:
        raise NexusError(problem)
    return out + ([Path(node).parent] if node else [])


def _rules(cwd: Path, main: Path, home: Path, private: tuple[Path, ...], extra: tuple[Path, ...]) -> dict[str, str]:
    """permissions.nexus.filesystem 的内容。放行的目录经过链接时，链接和真实位置都写上。"""
    rules = dict(BASE)
    for folder in (*_grants(main, cwd), home, *map(Path, extra)):
        if not folder.is_absolute() or not folder.is_dir():
            raise NexusError(f"要放行的 {folder} 不是绝对路径，或者不是现有的目录")
        key = lookup._key(folder)
        if len(key) == 1 or any(lookup._key(p)[:len(key)] == key for p in (Path.home(), *private)):
            raise NexusError(f"要放行的 {folder} 范围太大：它是整个磁盘，或者包含用户目录、数据目录、任务库")
        rules |= {str(folder): "read", str(folder.resolve()): "read"}
    if lookup._key(cwd) == lookup._key(main):  # 没有任务目录：工作目录里有任务库
        rules[str(main / "runtime")] = "deny"
    return rules


def _prefix(cwd: Path, rules: dict[str, str], program: list[str]) -> list[str]:
    if bad := next((p for p in (str(cwd), *rules) if "'" in p), None):  # TOML 单引号字符串里没有转义
        raise NexusError(f"路径 {bad} 里有单引号，不能写进沙箱的权限配置")
    table = "{" + ",".join(f"'{path}'='{mode}'" for path, mode in rules.items()) + "}"
    return [*program, "-c", "windows.sandbox=mxc", "-c", "default_permissions='nexus'", "-c", "permissions.nexus.extends=':workspace'",
            "-c", f"permissions.nexus.filesystem={table}", "sandbox", "-P", "nexus", "-C", str(cwd), "--"]


def _call(argv: list[str], cwd: Path, env: dict[str, str], timeout: float, start) -> tuple[int, bytes, bytes]:
    tree = start(lambda: agents.Tree(argv, cwd, subprocess.DEVNULL, False, env))
    try:
        out, err = agents._communicate(tree, None, timeout)
        return tree.proc.returncode, out, err
    except subprocess.TimeoutExpired:
        raw, problem = (b"", b""), tree.kill()
        try:
            raw = tree.proc.communicate(timeout=agents.REAP_SEC)
        except subprocess.TimeoutExpired:
            problem = problem or f"{agents.REAP_SEC:g} 秒内没能回收进程和输出管道"
        raise Timeout(argv, timeout, *raw, problem) from None
    finally:
        tree.close()


def _refused(code: int, out: bytes, err: bytes) -> Result | None:
    """codex 没有把沙箱启动起来（命令没有运行）时返回结果，否则返回 None。"""
    if code == NOT_STARTED or code == 1 and not out and err.startswith(b"Error:"):
        why = err.decode("utf-8", "replace").strip()[-500:] or "没有错误输出"
        return Result(UNSTARTED, out=out, err=err, reason=f"沙箱没有启动（codex 退出码 {code}）：{why}")


def _check(prefix: list[str], env: dict[str, str], cwd: Path, main: Path, base: Path, dbp: Path, start) -> Result | None:
    """自检，全部通过返回 None。git 只读状态，不刷新索引，所以工作目录里不留任何文件。"""
    (decoy := base / "decoy.txt").write_text("nexus", encoding="utf-8")
    python = main / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    argv = [str(python), "-I", "-B", str(script := base / "tmp" / "probe.py")]
    with socket.create_server(("127.0.0.1", 0)) as server:  # 不用 accept：连接排进队列就算连上了
        steps = [(DECOY, "read", str(decoy)), (WRITE_DATA, "write", str(base / "probe")), (WRITE_HOME, "write", str(base / "home" / "probe")),
                 (READ_DB, "read", str(dbp)), (CONNECT, "connect", server.getsockname()[1])]
        git = [lookup.git(main, cwd), "--no-optional-locks", "-c", "core.fsmonitor=false", "status", "--porcelain"]
        for inside in (False, True):
            where, todo = "沙箱里" if inside else "沙箱外", steps + [(STATUS, "status", git)] if inside else steps
            script.write_text(PROBE.replace("STEPS", repr(todo)), encoding="utf-8")
            try:
                code, out, err = _call([*prefix, *argv] if inside else argv, cwd, env, CHECK_SEC, start)
            except Timeout as e:
                left = f"；但清理失败：{e.problem}" if e.problem else ""
                return Result(UNCHECKED, reason=f"自检没通过：{where}的自检程序超过 {CHECK_SEC:g} 秒没有完成，已结束进程树{left}")
            if inside and (bad := _refused(code, out, err)):
                return bad
            try:
                found = json.loads(out)
            except ValueError:
                found = None
            if code or not isinstance(found, dict) or [*found] != [s[0] for s in todo]:
                tail = err.decode("utf-8", "replace").strip()[-500:]
                return Result(UNCHECKED, out=out, err=err, reason=f"自检没通过：{where}的自检程序没有给出结果（退出码 {code}）：{tail}")
            for label, problem in found.items():
                if inside and label != STATUS and not problem:
                    return Result(UNCHECKED, reason=f"自检没通过：{label}：沙箱里不应当做到，却做到了")
                if problem and not (inside and label != STATUS):
                    more = "" if inside else "，分不清是不是沙箱挡住的"
                    return Result(UNCHECKED, reason=f"自检没通过：{label}：{where}应当做到，却没有做到{more}（{problem}）")
    script.unlink()  # 正式命令从空的临时文件夹开始


def _clean(base: Path | None) -> None:
    """删掉这次的文件夹（没建成是 None）：遇到链接和目录联接只删它本身，不进入。刚结束的进程可能还占着文件，稍等重试；还是删不掉就写进日志。"""
    deadline = time.monotonic() + CLEAN_SEC
    while base and os.path.lexists(base):
        try:
            shutil.rmtree(base, onexc=_writable)
        except OSError as e:
            if time.monotonic() >= deadline:
                return log.warning("沙箱的临时文件夹 %s 没有删掉：%s", base, e)
            time.sleep(0.2)
