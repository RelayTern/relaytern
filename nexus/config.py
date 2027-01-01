"""读取并校验环境变量（NEXUS_PROJECT、NEXUS_DB、NEXUS_AGENT 等）。

对应 SPEC.md 第 2 节（配置）及第 1 节中 NEXUS_DB 必须在本地磁盘的约束。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

AGENTS = ("codex", "claude", "agy")
DEFAULT_STALE_MIN = 45
DEFAULT_WEB_PORT = 8765


class ConfigError(Exception):
    """配置错误：消息为中文，写明原因和修正方法。"""


@dataclass(frozen=True)
class Config:
    project: Path
    db: Path
    agent: str | None
    stale_min: int
    web_port: int


def project_slug(project: Path, *, name: str | None = None) -> str:
    """规范化指定名称或文件夹名，只保留小写 ASCII 字母、数字和连字符。"""
    return re.sub(r"[^A-Za-z0-9]+", "-", project.name if name is None else name).strip("-").lower()


def _is_network_path(raw: str) -> bool:
    # \\server\share、\\wsl.localhost\...，以及正斜杠写法 //server/share
    return raw.startswith("\\\\") or raw.startswith("//")


def _int_env(env: dict[str, str], name: str, default: int, lo: int, hi: int) -> int:
    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name}={raw!r} 不是整数；请改成 {lo}~{hi} 之间的整数，或删除该变量使用默认值 {default}。") from None
    if not lo <= value <= hi:
        raise ConfigError(f"{name}={value} 超出范围；请改成 {lo}~{hi} 之间的整数。")
    return value


def load(require_agent: bool = True, env: dict[str, str] | None = None) -> Config:
    """读取并校验配置。MCP 进程 require_agent=True，web 进程传 False。"""
    env = dict(os.environ) if env is None else env

    raw_project = env.get("NEXUS_PROJECT", "").strip()
    if not raw_project:
        cwd = Path.cwd()
        for root in (cwd, *cwd.parents):
            if (root / ".git").exists() and (root / ".nexus").is_dir():
                raw_project = str(root)
                break
        else:
            raise ConfigError("请在已接入 RelayTern 的项目中运行，或设置 NEXUS_PROJECT")
    if _is_network_path(raw_project):
        raise ConfigError(f"NEXUS_PROJECT={raw_project} 是网络路径；请使用本地磁盘上的项目目录。")
    project = Path(raw_project)
    if not project.is_absolute():
        raise ConfigError(f"NEXUS_PROJECT={raw_project} 不是绝对路径；请改成绝对路径，例如 F:/CGM。")
    project = project.resolve()
    if not project.is_dir():
        raise ConfigError(f"NEXUS_PROJECT={project} 不存在或不是目录；请检查路径。")
    if not (project / ".git").exists():
        raise ConfigError(f"NEXUS_PROJECT={project} 不是 git 根目录（缺少 .git）；请指向仓库根目录。")

    raw_db = env.get("NEXUS_DB", "").strip()
    if raw_db and _is_network_path(raw_db):
        raise ConfigError(f"NEXUS_DB={raw_db} 在网络共享上（SQLite WAL 不支持）；请改为本地磁盘路径，或删除该变量使用默认值。")
    db = Path(raw_db) if raw_db else project / "runtime" / "nexus.db"
    if not db.is_absolute():
        raise ConfigError(f"NEXUS_DB={raw_db} 不是绝对路径；请改成绝对路径。")
    db = db.resolve()
    if _is_network_path(str(db)):
        raise ConfigError(f"NEXUS_DB 解析后为网络路径 {db}；请改为本地磁盘路径。")
    db.parent.mkdir(parents=True, exist_ok=True)

    agent = env.get("NEXUS_AGENT", "").strip() or None
    if agent is not None and agent not in AGENTS:
        raise ConfigError(f"NEXUS_AGENT={agent!r} 无效；只能是 {' / '.join(AGENTS)} 之一，请修改 MCP 配置里的 env。")
    if require_agent and agent is None:
        raise ConfigError(f"缺少 NEXUS_AGENT；请在该 CLI 的 MCP 配置 env 中设为 {' / '.join(AGENTS)} 之一。")

    return Config(
        project=project,
        db=db,
        agent=agent,
        stale_min=_int_env(env, "NEXUS_STALE_MIN", DEFAULT_STALE_MIN, 1, 10080),
        web_port=_int_env(env, "NEXUS_WEB_PORT", DEFAULT_WEB_PORT, 1, 65535),
    )
