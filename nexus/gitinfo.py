"""Git 页只读接口（T-048）：仓库概览和提交历史。

git 调用沿用 T-047 的 ReviewGit（--no-optional-locks、GIT_TERMINAL_PROMPT=0、core.hooksPath 指向空、不写索引），
log 另加 --no-show-signature。分支、上游和领先 / 落后数直接取 push.status。不读任何 credential 相关配置，
远程地址里的用户名和密码去掉后才返回。查询失败时返回中文原因，不抛 500。
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit, urlunsplit

from fastapi import HTTPException

from nexus import push
from nexus.db import NexusError
from nexus.diff import ReviewGit
from nexus.gitops import Git

LIMIT_MAX, LIMIT_DEFAULT = 50, 20
SCP = re.compile(r"^(?:[^@/:\s]+@)?[^@/:\s]{2,}:(?!//)")  # git@github.com:owner/repo（scp 写法，排除 C: 这类盘符）
NOTHING = "没有要推送的提交"  # push.status 的这条只是状态，不算问题


def _try(git: Git, *args: str) -> str | None:
    try:
        return git._text(*args).strip()
    except NexusError:
        return None


def auth(url: str | None) -> str:
    """ssh 地址 → "ssh"，https 地址 → "https"，其他（本地路径、http、git:// 等）→ "unknown"。"""
    if not url:
        return "unknown"
    scheme = url.split("://", 1)[0].lower() if "://" in url else ""
    if scheme in ("ssh", "git+ssh", "ssh+git") or (not scheme and SCP.match(url)):
        return "ssh"
    return "https" if scheme == "https" else "unknown"


def clean_url(url: str | None) -> str | None:
    """https / http 地址去掉用户名和密码；其他带 scheme 的地址只去掉密码；地址里出现的 GitHub 令牌显示为 ***。"""
    if not url:
        return None
    try:
        parts = urlsplit(url)
        if "://" in url and "@" in parts.netloc:
            user, _, host = parts.netloc.rpartition("@")
            keep = "" if parts.scheme.lower() in ("http", "https") else user.split(":", 1)[0] + "@"
            url = urlunsplit(parts._replace(netloc=keep + host))
    except ValueError:
        url = push.USERINFO.sub(r"\1", url)
    return push.TOKEN.sub("***", url)


def _count(raw: bytes) -> int:
    """git status --porcelain=v1 -z 的条目数：重命名 / 复制条目后面跟着的原路径不单独计数。"""
    items, n, skip = raw.split(b"\0"), 0, False
    for item in items:
        if skip or not item:
            skip = False
            continue
        n += 1
        skip = item[:1] in (b"R", b"C") or item[1:2] in (b"R", b"C")
    return n


def overview(repo: Git) -> dict:
    git = ReviewGit(repo.project)
    st = push.status(git)
    problems = [p for p in (st.get("problem") or "").split("；") if p and p != NOTHING]
    remotes = (_try(git, "remote") or "").split()
    name = st["remote"] if st["remote"] in remotes else "origin" if "origin" in remotes else (remotes or [None])[0]
    raw = _try(git, "remote", "get-url", name) if name else None
    if not remotes:
        problems.append("没有配置远程仓库（git remote），请在命令行添加")
    elif not raw:
        problems.append(f"读取不到远程 {name} 的地址，请在命令行检查")
    try:
        dirty = _count(git._run("status", "--porcelain=v1", "-z", "--untracked-files=all"))
    except NexusError as e:
        dirty = None
        problems.append(f"读取工作区状态失败：{push._safe(str(e))[-300:]}")
    head = None
    if line := _try(git, "log", "-1", "--no-show-signature", "--format=%h%x00%s"):
        short, _, subject = line.partition("\0")
        head = {"hash": short, "subject": push._safe(subject)}
    else:
        problems.append("读取不到 HEAD（仓库可能还没有任何提交）")
    return {
        "branch": st["branch"], "upstream": st["upstream"], "remote": st["remote"], "ahead": st["ahead"], "behind": st["behind"],
        "remote_url": clean_url(raw), "auth": auth(raw), "dirty": dirty,
        "user_name": _try(git, "config", "--get", "user.name") or None,
        "user_email": _try(git, "config", "--get", "user.email") or None,
        "head": head, "problems": problems,
    }


def parse_limit(limit: str | None) -> int:
    text = str(LIMIT_DEFAULT) if limit is None else limit
    if not (len(text) <= 3 and text.isascii() and text.isdecimal()) or not 1 <= int(text) <= LIMIT_MAX:
        raise HTTPException(400, f"limit 必须是 1–{LIMIT_MAX} 的整数")
    return int(text)


def log(repo: Git, limit: str | None = None) -> dict:
    """最近 limit 条提交；pushed：在上游里为 True，不在为 False，判断不了时为 None。
    没有上游是正常情况，problem 为 None；有上游但比较失败（如本地没有远程跟踪分支）时 problem 写中文原因。"""
    n = parse_limit(limit)
    git = ReviewGit(repo.project)
    try:
        out = git._text("log", f"-n{n}", "--no-show-signature", "--format=%H%x00%h%x00%s%x00%an%x00%cI", "HEAD", "--")
    except NexusError as e:
        raise NexusError(f"读取提交历史失败：{push._safe(str(e))[-300:]}") from None
    st = push.status(git)
    local = problem = None
    if st["upstream"]:  # 不在上游里的提交 = HEAD 有、远程跟踪分支没有的那些
        try:
            local = set(git._text("rev-list", f"-n{n}", "@{upstream}..HEAD", "--").split())
        except NexusError as e:
            problem = f"无法判断提交是否已推送：{push._safe(str(e))[-300:]}"
    commits = []
    for line in out.splitlines():
        full, short, subject, author, when = (line.split("\0") + [""] * 5)[:5]
        if full:
            commits.append({"hash": short, "subject": push._safe(subject), "author": author, "time": when,
                            "pushed": None if local is None else full not in local})
    return {"commits": commits, "limit": n, "upstream": st["upstream"], "problem": problem}
