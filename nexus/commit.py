"""看板「提交并完成」（T-034，SPEC 第 5 节「一键提交」、第 6 节）。

git 写操作只有三种（CONFIRMED.md T-034 裁定），在任务所在的目录里执行；有任务目录的任务由 nexus/merge.py 调用 write()，之后再合并（T-106）：
  ① git --literal-pathspecs add --all -- <清单路径…> [.nexus/tasks/T-xxx.md]（60 秒）
  ② git commit -F -（提交说明从 stdin 传入，保留提交钩子；180 秒；GIT_TERMINAL_PROMPT=0）
  ③ ① 或 ② 失败时：git --literal-pathspecs reset -q -- <同一批路径>（只撤回暂存区，不碰工作区文件）
不推送，不改工作区文件，不回滚提交。前置检查每次提交时重新做（不信任 preview 的结果），全部通过才执行写操作。
只有人在看板上点按钮才会调用；MCP 工具里没有这个功能。
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

from pydantic import BaseModel

from nexus import db, exe, flow, integrity
from nexus.auto import checks
from nexus.auto.scheduler import BASE
from nexus.db import NexusError
from nexus.gitops import Git

MSG_MAX = 2000  # 提交说明上限（字）
OUT_MAX = 2000  # 失败时返回 git 输出的最后多少字
HOOK_CONF = ".pre-commit-config.yaml"  # 提交时会执行的配置：任何目录下的这个文件名都拒绝
RISKY = (".github/",)
_lock = threading.Lock()  # 同一个看板进程里，两个提交请求不能同时执行；T-035 的推送也用这把锁


class CommitIn(BaseModel):
    message: Any = ""  # 原样接收，由 _problems 校验（只认字符串）
    tests_confirmed: Any = False  # 只认 JSON true（不让 pydantic 把 "true"、1 转成 True）
    acceptance: Any = None  # 专用密钥代做人工验收的说明（T-136，nexus/asks.py）；本人提交时不看


class SyncIn(CommitIn):
    choice: str | None = None  # 看板「同步」（T-112）：规则文件变了时人的选择，是 commit-preview 给的凭据。不收提交号和路径，多写的一律不看


def _names(paths: list[str], limit: int = 10) -> str:
    more = f" 等 {len(paths)} 个" if len(paths) > limit else ""
    return "、".join(paths[:limit]) + more


def _protected(git: Git) -> tuple[str, ...]:
    """scheduler 的 BASE 加规则提交里 auto.toml 追加的（nexus/flow.py；工作区里没提交的不采用）。只看 protected，不受 auto.toml
    其他内容和模板的影响；读不到、格式不对就只用 BASE，照样检查。"""
    try:
        extra = (flow.rules(git).toml(flow.AUTO) or {})["auto"]["protected"]
    except (NexusError, KeyError, TypeError):
        extra = []
    return (*BASE, *(p for p in extra if isinstance(p, str))) if isinstance(extra, list) else BASE


def _blocked(rel: str, protected: tuple[str, ...]) -> bool:
    """受保护路径、.github/ 下的文件、.pre-commit-config.yaml；按大小写不敏感比较（Windows 文件系统）。"""
    r = rel.casefold()
    for p in (*protected, *RISKY):
        p = p.casefold().rstrip("/")
        if p and (r == p or r.startswith(p + "/")):
            return True
    return r.rsplit("/", 1)[-1] == HOOK_CONF


def _manifest(task: dict) -> dict | None:
    try:
        m = json.loads(task["approve_manifest"] or "null")
        return {"head": str(m["head"]), "files": dict(m["files"])}
    except (ValueError, KeyError, TypeError):
        return None


def _task_md(git: Git, key: str) -> tuple[str | None, bool]:
    """(.nexus/tasks/T-xxx.md 的相对路径，不存在为 None；是否被 .gitignore 忽略)。存在就一起提交。"""
    rel = f".nexus/tasks/{key}.md"
    if not (git.project / rel).is_file():
        return None, False
    try:
        git._run("check-ignore", "-q", "--", rel)  # 退出码 0 = 被忽略
        return rel, True
    except NexusError:
        return rel, False


def loose(git: Git, md: str | None) -> bool:
    """任务文档还没提交（被忽略的不算）。dirty() 不看 .nexus/，要另外查。"""
    return bool(md and git._run("status", "--porcelain=v1", "--untracked-files=all", "--", md))


def committed(git: Git, m: dict, md: str | None) -> bool:
    """任务目录（T-106）：内容都已经提交到任务分支。HEAD 不是清单的 head，就是评审之后提交过；清单为空时只看任务文档。主目录里总是 False。"""
    return bool(git.sync) and not git.dirty() and (git.head() != m["head"] or not m["files"] and not loose(git, md))


def _check(dbp: Path, git: Git, task_id: Any) -> tuple[dict, dict | None, list[str], str | None, dict | None]:
    """前置检查 1–6（只读）。返回 (任务, 清单, 不通过的原因, 任务文档路径, 全量测试通过的结果)。
    测试结果（T-068）只在 HEAD 和现在的改动都与清单一致、跑的命令也和已提交的 [tests] 一致（T-120）时有效，否则为 None，
    要重新测试或由人勾选确认。"""
    task = db.task_detail(dbp, task_id)["task"]
    out: list[str] = []
    if task["status"] != "approve":
        out.append(f"任务不是待人工确认（当前状态 {task['status']}）")
    md, ignored = _task_md(git, db.fmt_id(task["id"]))
    m = _manifest(task)
    if m and committed(git, m, md):  # 上次提交后断了，或者人自己提交过：不再提交，直接去核对、合并
        if loose(git, md):
            out.append(f"任务文档 {md} 还没有提交，请在任务目录里把它也提交")
        same = not integrity.drift(git, task["approve_manifest"])
        return task, {**m, "committed": True}, out, md, checks.passed(dbp, git, task) if same else None
    if ignored:  # 被忽略时 git add 会失败；不强制添加，改为人工提交
        out.append("任务文档被 .gitignore 忽略，请人工提交")
    if not m or not (m["files"] or git.sync and md):  # 任务目录里清单为空是内容都在之前的提交里了，可以只提交任务文档
        out.append("评审通过时没有记录改动清单（或清单为空）")
        return task, None, out, md, None
    head, now = git.head(), integrity.manifest(git)  # 重新生成的清单里的 head 也要比对（期间 HEAD 可能变了）
    if moved := next((h for h in (head, now["head"]) if h != m["head"]), None):
        out.append(f"当前 HEAD {moved[:12]} 不等于评审通过时的 {m['head'][:12]}")
    now, old = now["files"], m["files"]
    if diff := sorted(r for r in set(now) | set(old) if now.get(r, 0) != old.get(r, 0)):
        out.append("现在的改动和评审通过时不完全相同：" + _names(diff))
    tests = None if moved or diff else checks.passed(dbp, git, task)
    protected = _protected(git)
    if bad := [r for r in sorted(old) if _blocked(r, protected)]:
        out.append("清单里有受保护路径或提交时会执行的配置：" + _names(bad))
    if bad := [r for r in sorted(old) if old[r] == integrity.UNREADABLE]:
        out.append("清单里有无法读取的文件：" + _names(bad))
    if staged := integrity._split(git._run("diff", "--cached", "--name-only", "-z")):
        out.append("暂存区已经有内容，请先清空暂存区：" + _names(staged))
    return task, m, out, md, tests


def preview(dbp: Path, git: Git, task_id: Any) -> dict:
    """只读，供确认框显示：files（路径和 新增/修改/删除）、task_md、默认提交说明、problems（为空才允许提交）、
    tests（这份清单的全量测试通过结果；没有为 None，要由人勾选确认）。"""
    task, m, problems, md, tests = _check(dbp, git, task_id)
    files = []
    if m:
        rels = sorted(m["files"])
        before = integrity._each(git, ("rev-parse",), [f"{m['head']}:{r}" for r in rels])  # 评审时 HEAD 里有没有
        files = [{"path": r, "status": "删除" if m["files"][r] is None else "修改" if b else "新增"}
                 for r, b in zip(rels, before)]
    return {"files": files, "task_md": md is not None,
            "message": message(task), "problems": problems, "tests": tests,
            **({"committed": bool(m and m.get("committed"))} if git.sync else {})}


def message(task: dict) -> str:  # 自动生成的提交说明：确认框里的默认内容，专用密钥只能用它
    return f"feat: {' '.join(str(task['title']).split())} ({db.fmt_id(task['id'])})"


def _git(git: Git, args: list[str], timeout: int, data: bytes | None = None) -> None:
    """执行一条 git 写命令：列表参数、不经过 shell、stdin 不继承（commit 时从 stdin 传提交说明）。"""
    stdin = {"input": data} if data is not None else {"stdin": subprocess.DEVNULL}
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    program = exe.git(git.project, git.main)
    try:
        p = subprocess.run([program, "-c", "core.quotepath=false", *args], cwd=git.project, capture_output=True,
                           timeout=timeout, env=env, **stdin)
    except subprocess.TimeoutExpired as e:  # 超时说明后附上已捕获输出（如钩子输出）的最后 2000 字
        out = _tail(e.stdout, e.stderr)
        name = args[1] if args[0].startswith("--") else args[0]
        raise NexusError(f"git {name} 超过 {timeout} 秒未完成" + (f"。已捕获的输出：\n{out}" if out else "")) from None
    except OSError as e:
        raise NexusError(f"无法运行 git：{e}") from None
    if p.returncode != 0:
        raise NexusError(_tail(p.stdout, p.stderr) or f"git 退出码 {p.returncode}")


def _tail(stdout: bytes | None, stderr: bytes | None) -> str:
    return ((stdout or b"") + b"\n" + (stderr or b"")).decode("utf-8", "replace").strip()[-OUT_MAX:]


def _paths(git: Git, args: list[str], paths: list[str], timeout: int) -> None:
    for i in range(0, len(paths), integrity.CHUNK):  # 分批：Windows 命令行长度有限
        _git(git, ["--literal-pathspecs", *args, "--", *paths[i:i + integrity.CHUNK]], timeout)


@contextmanager
def locked() -> Iterator[None]:
    if not _lock.acquire(blocking=False):
        raise NexusError("另一个提交或推送正在进行；请等它结束后再试。")
    try:
        yield
    finally:
        _lock.release()


def commit(dbp: Path, git: Git, task_id: Any, message: Any, tests_confirmed: Any, check: Callable[[], str | None] = lambda: None) -> dict:
    """check 由专用密钥的合并传入（nexus/asks.py）：拿到锁以后先调用，条件不满足时抛出，满足时返回验收说明。本人提交没有这一步。"""
    with locked():
        accept = check()
        new = write(dbp, git, task_id, message, tests_confirmed)
        done = db.mark_done(dbp, git, task_id, force=False, accept=accept)  # 核对不一致时抛 Mismatch（409），提交保留、不回滚
        return {"task": done, "commit": new}


def write(dbp: Path, git: Git, task_id: Any, message: Any, tests_confirmed: Any) -> str:
    """检查并提交，返回新提交；git 指向任务所在的目录。调用方要拿着 _lock，并负责之后的核对和完成。"""
    task, m, problems, md, tests = _check(dbp, git, task_id)
    if tests_confirmed is not True and not tests:
        problems.append("没有勾选「我已跑过全量测试」，也没有对应这份清单的自动测试通过结果（测试命令也要和已提交的 [tests] 一致）")
    text = message.strip() if isinstance(message, str) else ""
    if not text:
        problems.append("提交说明不能为空")
    elif len(text) > MSG_MAX:
        problems.append(f"提交说明不能超过 {MSG_MAX} 字（现在 {len(text)} 字）")
    try:  # 第一次写操作之前就编码好（如单独的代理码位会失败），后面复用
        data = text.encode("utf-8") + b"\n"
    except UnicodeEncodeError:
        problems.append("提交说明里有无法编码成 UTF-8 的字符")
    key = db.fmt_id(task["id"])
    if problems or m is None:
        raise NexusError(f"{key} 不能一键提交：" + "；".join(problems) + "。没有执行任何写操作。")
    paths = sorted(m["files"]) + ([md] if md else [])
    try:
        _paths(git, ["add", "--all"], paths, 60)
        _git(git, ["commit", "-F", "-"], 180, data)
    except NexusError as e:
        try:
            _paths(git, ["reset", "-q"], paths, 60)
            undo = "已撤回暂存区"
        except NexusError as e2:
            undo = f"撤回暂存区也失败了，请人工检查暂存区（{e2}）"
        raise NexusError(f"{key} 提交失败，{undo}，任务状态不变。git 输出：\n{e}") from None
    new = git.head()
    parents = git._text("rev-list", "--parents", "-n", "1", new).split()[1:]
    if parents != [m["head"]]:
        raise NexusError(f"新提交 {new[:12]} 的父提交不是原来的 HEAD {m['head'][:12]}；提交已保留，任务状态不变，请人工检查。")
    return new
