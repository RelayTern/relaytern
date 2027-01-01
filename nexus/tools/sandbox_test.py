"""自动调起的 Claude 实现任务时，只用这条命令跑测试（T-123，SPEC 第 14 节「Claude 的测试权限」，CONFIRMED.md「沙箱隔离」）。

在任务目录里运行：<Nexus 的 python> -P -m nexus.tools.sandbox_test <pytest 参数>。经 nexus/sandbox.py 用主目录 .venv 的 Python 跑 pytest，
输出和退出码原样返回。主目录、放行目录和超时都从当前目录算出，参数全部交给 pytest。测试没有运行或没跑完时，退出码是 CODES 里的
（pytest 自己只用 0 到 5），标准错误最后一行以 MARK 开头写明原因；绝不改用没有沙箱的方式。"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

from nexus import db, exe, sandbox, worktree
from nexus.auto import checks
from nexus.db import NexusError
from nexus.gitops import Git

MARK, REFUSED, TIMEOUT = "[nexus 沙箱]", "refused", "timeout"
CODES = {sandbox.UNSTARTED: 90, sandbox.UNCHECKED: 91, REFUSED: 92, TIMEOUT: 93}  # 沙箱没有启动、自检没通过、不能在这里运行、超时
RULE = re.compile(r"(Bash|PowerShell)\(.*pytest", re.I | re.S)  # .claude 的设置里放行 pytest 的规则
UNSAFE = re.compile(r'["%&|<>^!\x00-\x1f]')  # 规则要写进命令行：claude 可能是 .cmd，cmd.exe 会重新解释这些字符


def pytest_rules(*roots: Path) -> list[str]:
    """这些目录的 .claude 设置里放行 pytest 的规则，调度器调起 Claude 时逐条禁用。读不了或不能安全地写进命令行时抛 NexusError。"""
    out = []
    for path in dict.fromkeys(r / ".claude" / name for r in roots for name in ("settings.json", "settings.local.json")):
        try:
            if os.path.lexists(path):
                out += [r for r in json.loads(path.read_text(encoding="utf-8-sig")).get("permissions", {}).get("allow", []) if RULE.match(r)]
        except (OSError, ValueError, AttributeError, TypeError) as e:
            raise NexusError(f"读不了 {path}（{e}），不知道要禁用哪些放行 pytest 的规则") from None
    if bad := next(filter(UNSAFE.search, out), None):
        raise NexusError(f".claude 的设置里放行 pytest 的规则 {bad!r} 含有特殊字符，不能安全地禁用；请人工改掉它")
    return list(dict.fromkeys(out))


def run(cwd: Path, args: list[str]) -> sandbox.Result:
    folder, name = cwd.parent, cwd.name
    main = folder.parent / folder.name.removesuffix("-wt")
    if not (re.fullmatch(r"T-\d{3,9}", name) and folder.name.endswith("-wt") and (main / ".git").is_dir()):
        raise NexusError(f"当前目录 {cwd} 不是任务目录 <主目录>-wt/T-xxx")
    dbp = Path(os.environ.get("NEXUS_DB", "").strip() or main / "runtime" / "nexus.db")
    if (at := worktree.git_for(dbp, git := Git(main), name)) is git or exe._key(at.project) != exe._key(cwd):
        raise NexusError(f"{cwd} 不是登记过的任务目录")
    if not ((tests := checks._config(dbp, git, {"id": db.parse_id(name)})) and tests.sandbox):
        raise NexusError("这个任务用的 .nexus/auto.toml 里 [tests] 没有写 sandbox = true")
    if not (data := Path(os.environ.get("NEXUS_DATA_DIR", "").strip() or exe.INSTALL.parent / "NexusData")).is_absolute():
        raise NexusError(f"NEXUS_DATA_DIR={data} 不是绝对路径")
    python = main / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    return sandbox.run([str(python), "-m", "pytest", *args], cwd, main, data, dbp, tests.timeout, tuple(map(Path, tests.read)))


def main(args: list[str]) -> int:
    os.environ.pop("TMPDIR", None)  # agent 的 shell 可能设了它；沙箱里的临时文件夹只由 sandbox.py 指定
    try:
        r = run(Path.cwd().resolve(), args)
        state, reason, out, err = r.state, r.reason, r.out, r.err
    except sandbox.Timeout as e:
        state, out, err = TIMEOUT, e.output or b"", e.stderr or b""
        reason = f"超过 {e.timeout:g} 秒没有完成，已结束进程树" + (f"；但清理失败：{e.problem}" if e.problem else "")
    except Exception as e:  # 兜底：没处理的异常会让退出码变成 1，和测试失败分不清
        state, reason, out, err = REFUSED, str(e) if isinstance(e, NexusError) else f"{type(e).__name__}: {e}", b"", b""
    if state != sandbox.DONE:
        what = "没有跑完" if state == TIMEOUT else "没有运行"
        err += f"\n{MARK} 测试{what}，不是测试失败（退出码 {CODES[state]}）：{' '.join(reason.split())}\n".encode()
    for stream, raw in ((sys.stdout, out), (sys.stderr, err)):  # 写原始字节，不经过控制台编码
        stream.buffer.write(raw)
        stream.flush()
    code = CODES.get(state, 0) or r.code
    return code - (1 << 32) if code >= 1 << 31 else code  # Windows 异常退出的代码超出 sys.exit 能用的范围


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
