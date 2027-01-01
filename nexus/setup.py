"""在看板上接入已有项目，和修改「允许的工作根目录」（T-146，SPEC 第 8 节「添加项目」）。只装在总入口上。

先预览（只读），人确认以后重新算一次，和预览的一样才写。要写什么由 nexus/tools/attach.py 决定，这里负责检查目录、提交、登记和启动子看板。
git 写操作只有三种（CONFIRMED.md「安装和首次使用向导」：第六处允许在已有项目里执行 git 写操作的地方），写法和 commit.py 一样：
  ① git --literal-pathspecs add -- <接入写的文件>（60 秒）
  ② git commit -F -（提交说明从 stdin 传入；用项目自己的用户名和钩子；180 秒）
  ③ ① 或 ② 失败时：git --literal-pathspecs reset -q -- <同一批文件>（只撤回暂存区，文件留着）
不推送。项目正在合并或变基、暂存区里已经有内容等情况（_blocked）不提交，文件照写，由人手动提交。
"""

from __future__ import annotations

import difflib
import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any, NamedTuple

from fastapi import Body, FastAPI
from pydantic import BaseModel

from nexus import auth, commit, config, db, projects, reply
from nexus.chat.files import within
from nexus.db import NexusError
from nexus.gitops import Git
from nexus.hub import Hub
from nexus.integrity import _split
from nexus.tools import attach

MESSAGE, ENGLISH = "chore: 接入 RelayTern", "chore: connect RelayTern"  # 按这个项目 AI 的回复语言选
BUSY = {"MERGE_HEAD": "合并", "CHERRY_PICK_HEAD": "拣选提交（cherry-pick）", "REVERT_HEAD": "撤销提交（revert）",
        "rebase-merge": "变基", "rebase-apply": "变基"}  # Git 目录里有这个文件或目录，就是正在做


class AttachIn(BaseModel):
    path: str = ""
    name: str = ""  # 英文名，不填时用目录名
    lang: reply.Lang = "zh"  # 添加时的界面语言，还没有任务库的项目用它作 AI 的回复语言（T-153）
    commit: Any = False  # 顺便提交，只认 JSON true。下面两项只在确认时看
    token: str = ""  # 预览时给的凭据


class Ready(NamedTuple):
    plan: attach.Plan
    paths: list[str]  # 要提交的文件：接入要写的，去掉被忽略的
    problem: str  # 不能顺便提交的原因，能提交时是空串
    token: str

    def rel(self, change: attach.Change) -> str:
        return change.path.relative_to(self.plan.project).as_posix()


# ---------- 预览：只读 ----------


def _folder(hub: Hub, raw: str) -> Path:
    """检查目录。专用密钥要有「新建项目」授权，而且只能用允许的工作根目录里的；本人不受这个限制。"""
    if who := db.VIA.get():
        if "project" not in who.grants:  # 确认时登录检查已经拦下，这里是给预览的：没有授权就不能看目录里的内容
            raise db.Denied(f"「{auth.GRANTS['project']}」需要本人授权，请让本人在设置页给「{who.name}」打开。什么都没做。", ["没有「新建项目」授权"])
        projects.require_root(hub.data, raw)
    path = projects._absolute(raw)
    if not path.is_dir():
        raise NexusError(f"没有这个目录：{path}")
    real = path.resolve(strict=True)
    if real != path or any(p.is_symlink() or p.is_junction() for p in (path, *path.parents)):
        raise NexusError(f"路径经过链接、联接点、映射的盘符或短文件名，请改填真实的完整路径：{real}")
    for what, other in (("安装目录", hub.home), ("安装目录", attach.INSTALL), ("数据目录", hub.data)):
        if within(real, other) or within(other, real):
            raise NexusError(f"这个目录和 RelayTern 的{what} {other} 重叠，不能接入。")
    return real


def _name(hub: Hub, path: Path, typed: str) -> str:
    """接入后的项目名。名称不能和登记过的其他项目、总入口重复；已经登记并接入的不用再接。"""
    items = projects.registry(hub.data)  # 读不了时在这里停下
    listed = hub.scan()
    mine = next((c for c in listed if c.path.resolve() == path), None)
    if mine and (path / ".mcp.json").is_file() and (path / ".nexus").is_dir():
        raise NexusError(f"这个项目已经接入过，在项目列表里叫 {mine.name}，不用再添加。")
    old = next((i["name"] for i in items if isinstance(i, dict) and isinstance(i.get("name"), str) and projects.path_of(i) == path), "")
    slug = config.project_slug(path, name=typed) if typed else config.project_slug(path, name=old) or config.project_slug(path)
    if not slug or projects._reserved(slug):
        raise NexusError("请填一个英文名，要有英文字母或数字，不能是 con 这样的系统保留名。" + ("" if typed else "目录名里没有能用的字。"))
    used = {config.project_slug(hub.home): hub.home, **{c.name: c.path for c in listed if c is not mine}}
    if slug in used:
        raise NexusError(f"名称 {slug} 已经被 {used[slug]} 使用，请填一个不同的英文名。")
    return slug


def _ignored(git: Git, paths: list[str]) -> set[str]:
    try:
        return set(git._text("check-ignore", "--", *paths).splitlines())
    except NexusError:  # 退出码 1：一个都没有被忽略
        return set()


def _blocked(git: Git, paths: list[str], merged: list[str]) -> str:
    """现在能不能顺便提交，不能时返回原因。merged 是要提交的文件里原来就有的。"""
    states = git._text("rev-parse", *(arg for name in BUSY for arg in ("--git-path", name))).splitlines()
    if doing := next((what for what, state in zip(BUSY.values(), states) if (git.project / state).exists()), None):
        return f"这个项目正在{doing}，请先完成或取消"
    if staged := _split(git._run("diff", "--cached", "--name-only", "-z")):
        return f"暂存区里已经有内容（{commit._names(staged)}），提交会把它们一起带上"
    try:
        git._run("symbolic-ref", "-q", "HEAD")
    except NexusError:
        return "这个项目现在没有停在任何分支上，提交了容易丢"
    if merged and (dirty := [line[3:] for line in _split(git._run("status", "--porcelain=v1", "-z", "--untracked-files=all", "--", *merged))]):
        return f"要合并的文件里有你还没提交的内容（{commit._names(dirty)}），提交会把它们一起带上"
    return "" if paths else "要写的文件都被 .gitignore 忽略了"


def look(hub: Hub, body: AttachIn) -> Ready:
    path = _folder(hub, body.path.strip().strip('"'))  # 资源管理器的「复制文件地址」带引号
    slug = _name(hub, path, body.name.strip())
    try:
        plan = attach.plan(path, attach.PORT, name=None if slug == config.project_slug(path) else slug)
    except (ValueError, OSError, subprocess.SubprocessError) as e:
        raise NexusError(f"不能接入：{e}") from None
    if not any(c.status == "新建" for c in plan.changes):
        raise NexusError("这个项目已经接入过，只是不在项目列表里。双击它的 start-nexus.bat 启动一次就会登记，重启总入口后出现在列表里。")
    git, todo = Git(path), [c for c in plan.changes if c.after is not None]
    rels = {c.path.relative_to(path).as_posix(): c for c in todo}
    ignored = _ignored(git, list(rels))
    paths = [rel for rel in rels if rel not in ignored]
    problem = _blocked(git, paths, [rel for rel in paths if rels[rel].before is not None])
    digest = [[str(c.path), c.status, *(None if raw is None else hashlib.sha256(raw).hexdigest() for raw in (c.before, c.after))] for c in plan.changes]
    token = hashlib.sha256(json.dumps([str(path), slug, paths, problem, digest]).encode()).hexdigest()
    return Ready(plan, paths, problem, token)


def _lines(change: attach.Change) -> list[str]:
    """合并的文件：前面带 + 的是多出来的行，带 - 的是被换掉的行。"""
    if change.status != "合并":
        return []
    old, new = (raw.decode("utf-8-sig").splitlines() for raw in (change.before, change.after))
    return [line for line in list(difflib.unified_diff(old, new, lineterm="", n=0))[2:] if not line.startswith("@@")]


def view(ready: Ready) -> dict:
    """预览：每个文件会新建、合并还是跳过，合并后多出来的内容，能不能顺便提交。"""
    files = [{"path": (rel := ready.rel(c)), "status": c.status, "lines": _lines(c), "ignored": c.after is not None and rel not in ready.paths}
             for c in ready.plan.changes]
    return {"path": str(ready.plan.project), "name": ready.plan.slug, "files": files, "commit_problem": ready.problem, "token": ready.token}


# ---------- 确认以后：写文件、提交、登记、启动 ----------


def _write(ready: Ready) -> None:
    done: list[str] = []
    for change in ready.plan.changes:
        try:
            attach.write(change)
        except OSError as e:
            raise NexusError(f"写 {ready.rel(change)} 时失败：{e}。已经写好的文件：{'、'.join(done) or '没有'}。没有提交，也没有登记；处理好以后重新预览，会接着写剩下的。") from None
        if change.after is not None:
            done.append(ready.rel(change))


def _commit(git: Git, paths: list[str], message: str) -> str:
    """只提交 paths，返回新提交。失败时撤回暂存区，文件留着。"""
    try:
        commit._paths(git, ["add"], paths, 60)
        if extra := set(_split(git._run("diff", "--cached", "--name-only", "-z"))) - set(paths):  # 检查以后别的程序又暂存了内容
            raise NexusError(f"暂存区里多了别的内容：{commit._names(sorted(extra))}")
        commit._git(git, ["commit", "-F", "-"], 180, message.encode() + b"\n")
    except NexusError as e:
        try:
            commit._paths(git, ["reset", "-q"], paths, 60)
        except NexusError as e2:
            raise NexusError(f"提交失败，撤回暂存区也失败了，请检查暂存区（{e2}）。git 输出：\n{e}") from None
        raise NexusError(f"提交失败，暂存区已撤回。git 输出：\n{e}") from None
    return git.head()


def confirm(hub: Hub, body: AttachIn) -> dict:
    projects._require_board()
    with commit.locked():  # 同一个看板里，接入、提交和推送不会同时执行
        ready = look(hub, body)
        if body.token != ready.token:
            raise NexusError("和预览时的不一样了，什么都没写。请重新预览，核对以后再确认。")
        _write(ready)
        path, made, why = ready.plan.project, "", "你没有选「顺便提交这些文件」"
        message = ENGLISH if reply.after_start(path, body.lang) == "en" else MESSAGE
        if body.commit is True:
            try:
                made, why = ("", ready.problem) if ready.problem else (_commit(Git(path), ready.paths, message), "")
            except NexusError as e:
                why = str(e)
        project, problem = None, ""
        try:
            reply.start(path, body.lang)
            projects.register(hub.data, path, ready.plan.slug)
            project = projects.open_board(hub, path)
        except (NexusError, OSError) as e:
            problem = f"文件已经写好，但没有登记或启动成功：{e} 请双击项目里的 start-nexus.bat 打开它。"
    files = " ".join(f'"{p}"' for p in ready.paths)
    manual = [] if made or not files else [f'git -C "{path}" add -- {files}', f'git -C "{path}" commit -m "{message}" -- {files}']
    return {"name": ready.plan.slug, "path": str(path), "commit": made, "uncommitted": why, "manual": manual,
            "plugin": ready.plan.plugin, "project": project, "problem": problem}


def mount(app: FastAPI, hub: Hub) -> None:
    @app.post("/api/hub/attach/preview")
    def preview(body: AttachIn) -> dict:
        return view(look(hub, body))

    @app.post("/api/hub/attach")
    def attach_now(body: AttachIn) -> dict:
        return confirm(hub, body)

    @app.post("/api/hub/work-root")
    def work_root(root: str = Body("", embed=True)) -> dict:  # 只有本人能改（auth.TABLE）；空串是清除
        return {"work_root": projects.set_work_root(hub.data, root.strip().strip('"'), hub.home)}
