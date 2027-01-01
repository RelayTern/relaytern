"""看板共用的 auto.toml 配置校验。自动调度固定使用开启时的规则，群聊和连接测试独立读取项目的规则提交。"""

from pathlib import Path
from typing import NamedTuple

from nexus import flow
from nexus.db import NexusError
from nexus.gitops import Git

DEFAULT_WINDOW = 200_000


class Plan(NamedTuple):
    """[tests] 的内容（T-068、T-122）。"""
    command: tuple[str, ...]  # 参数列表，不经过 shell
    timeout: int  # 秒；command 和 outside 各算各的
    sandbox: bool = False  # true：command 在沙箱里运行（nexus/sandbox.py）
    read: tuple[str, ...] = ()  # 沙箱里额外只读放行的目录，绝对路径
    outside: tuple[str, ...] = ()  # 沙箱里通过以后，在沙箱外另跑的命令；空的就是没有


def _int(raw, what: str, lo: int, hi: int) -> int:
    if type(raw) is not int or not lo <= raw <= hi:
        raise NexusError(f".nexus/auto.toml 里 {what}={raw!r} 无效：必须是 {lo} 到 {hi} 之间的整数。")
    return raw


def _tests(raw, path: str) -> Plan | None:
    """校验 [tests]，哪一项不对就写明哪一项。没有这一段返回 None。"""
    if raw is None:
        return None
    raw = raw if isinstance(raw, dict) else {}
    words = lambda v: isinstance(v, list) and all(isinstance(a, str) and "\0" not in a for a in v)  # noqa: E731
    program = lambda v: words(v) and bool(v) and bool(v[0].strip())  # noqa: E731
    sandbox, read = raw.get("sandbox", False), raw.get("read", [])
    extra = sorted(set(raw) - {"command", "timeout_sec", "sandbox", "read", "outside"})
    for bad, why in (
            (extra, f"只能写 command、timeout_sec、sandbox、read、outside，多了：{'、'.join(extra)}"),
            (not program(raw.get("command")), "command 必须是非空的参数列表（都是字符串）"),
            (type(sandbox) is not bool, "sandbox 必须是 true 或 false（不加引号）"),
            (not (words(read) and all(Path(p).is_absolute() and "'" not in p for p in read)), "read 必须是绝对路径的列表，路径里不能有单引号"),
            ("outside" in raw and not program(raw["outside"]), "outside 必须是非空的参数列表（都是字符串），不需要就删掉这一项"),
            (sandbox is not True and {"read", "outside"} & set(raw), "read 和 outside 只有在 sandbox = true 时才能写")):
        if bad:
            raise NexusError(f"{path} 的 [tests] 无效：{why}。")
    return Plan(tuple(raw["command"]), _int(raw.get("timeout_sec", 1200), "[tests] timeout_sec", 1, 6 * 3600),
                sandbox, tuple(read), tuple(raw.get("outside", ())))


def compact_window(auto: dict) -> int:
    key = "claude_auto_compact_window"
    return _int(auto.get(key, DEFAULT_WINDOW), key, 1, 2**31 - 1)


def project_window(project: Path) -> int:
    """群聊和连接测试不依赖自动流转开关，项目没有可用的自动配置时仍可启动。"""
    try:
        data = flow.rules(Git(project)).toml(flow.AUTO) or {}
        if isinstance(auto := data.get("auto"), dict):
            return compact_window(auto)
    except (NexusError, OSError):
        pass
    return DEFAULT_WINDOW
