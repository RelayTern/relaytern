"""查找要启动的程序（agent CLI、gh、git）：只搜 PATH 里明确列出的目录，返回绝对路径（SPEC 第 12 节）。

直接用裸名称启动时，Windows 会先找当前目录，项目里放一个同名程序就会被运行；所以 nexus 里一律先在这里解析。
"""

from __future__ import annotations

import ctypes
import os
import shutil
from pathlib import Path

from nexus.db import NexusError

INSTALL = Path(__file__).resolve().parents[1]  # Nexus 安装目录：这里的同名程序不可信
NO_CWD = "NoDefaultCurrentDirectoryInExePath"  # 看板和 MCP 服务启动时设成 1：Windows 按裸名称找程序时不再搜当前目录（第二道防线）
GIT = "git.exe" if os.name == "nt" else "git"  # Windows 只认 git.exe：批处理脚本会让 cmd.exe 重新解释参数里的文件名

NO_POPUP = 0x1 | 0x2 | 0x8000  # SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX | SEM_NOOPENFILEERRORBOX


def prepare_children() -> None:
    """启动外部程序之前调用，本进程和它启动的程序都继承：按裸名称找程序时不搜当前目录；Windows 出错时直接返回，不弹窗口。
    不关掉弹窗的话，启动内容无效的 .exe 时会弹出「不支持的 16 位应用程序」，没人点它，启动就一直不返回，超时也管不到。"""
    os.environ[NO_CWD] = "1"
    if os.name == "nt":
        ctypes.windll.kernel32.SetErrorMode(ctypes.windll.kernel32.GetErrorMode() | NO_POPUP)


def _key(p) -> tuple[str, ...]:
    """resolve 后的绝对路径，逐段转成小写：目录一律这样比较（大小写不敏感；..、8.3 短名、链接都先还原）。"""
    return tuple(s.casefold() for s in Path(p).resolve().parts)


def _inside(exe: str, root: Path, subtree: bool) -> bool:
    """exe 是否就在 root 里（subtree 时含各级子目录）：真实文件的路径，以及原样路径的每一级上级目录，都 resolve 后比较。"""
    r, real, dirs = _key(root), _key(exe), [_key(a) for a in Path(exe).parents]
    return (real[:len(r)] == r or r in dirs) if subtree else (real[:-1] == r or dirs[0] == r)


def locate(name: str, untrusted: tuple[Path, ...] = ()) -> tuple[str | None, str | None]:
    """解析裸名称：只在 PATH 里明确列出的目录中查找，跳过空项和 .（shutil.which 在 Windows 上会先搜当前目录）。
    返回 (路径, 不可信的原因)，找不到时路径为 None。结果必须是绝对路径，且不能位于 untrusted（项目根目录、群的工作目录）
    或 Nexus 安装目录之下，也不能就在看板进程的当前目录（os.getcwd()）里：那里的同名程序可能顶替已安装的 CLI，
    绕开它自己的只读策略。当前目录只排除它本身（Windows 隐式搜索的就是它；它的子目录可能是 PATH 里正常的目录）。"""
    dirs = [d for d in os.environ.get("PATH", "").split(os.pathsep) if os.path.normpath(d.strip()) != "."]
    exe = next(filter(None, (shutil.which(os.path.join(d, name)) for d in dirs)), None)  # 带目录时 which 不搜当前目录
    if exe and not Path(exe).is_absolute():
        return exe, f"可执行文件 {name} 解析为相对路径 {exe}（PATH 里有相对目录），不可信；请把 PATH 里的这一项改成绝对路径"
    roots = [(r, True) for r in (*untrusted, INSTALL)] + [(Path(os.getcwd()), False)]
    if exe and (hit := next(((r, sub) for r, sub in roots if _inside(exe, r, sub)), None)):
        return exe, (f"可执行文件 {name} 解析为 {exe}，位于 {hit[0]}{' 之下' if hit[1] else '（看板进程的当前目录）'}（项目根目录、"
                     "RelayTern 安装目录、群的工作目录和看板进程当前目录里的同名程序不可信）；请删除它，或从 PATH 里去掉这个目录")
    return exe, None


def git(*untrusted: Path) -> str:
    """git 的绝对路径，规则同 locate（untrusted：项目根目录等）。找不到或不可信时抛 NexusError，不退回到用裸名称启动。"""
    exe, problem = locate(GIT, untrusted)
    if problem:
        raise NexusError(f"{problem}。没有运行 git。")
    if exe is None:
        raise NexusError("找不到 git 命令；请安装 Git for Windows，并确认 git 在 PATH 中，然后重启看板。")
    return exe
