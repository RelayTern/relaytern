"""人工审查只读视图。先和通过评审的清单逐字匹配，再读取单个文件。"""

import hashlib
import io
import os
import re
import stat
import subprocess
from pathlib import Path

from fastapi import HTTPException

from nexus import commit, db, exe, integrity, worktree
from nexus.gitops import PATHSPEC, TIMEOUT, Git

MAX_BYTES = 2 * 1024 * 1024
MAX_LINES = 3000
HUNK = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


class ReviewGit(Git):
    def _run(self, command: str, *args: str) -> bytes:
        # preview 还会调用 rev-parse、hash-object 等，它们不接受 diff 专用参数。
        flags = ["--no-color", "--no-ext-diff", "--no-textconv"] if command == "diff" else []
        if command == "rev-parse":
            # 否则不存在的 HEAD:文件[1] 会被当作通配路径原样输出，预览会把它误当成哈希。
            flags = ["--revs-only"]
        cmd = [exe.git(self.project, self.main),"--no-optional-locks", "-c", "core.quotepath=false", "-c", "core.fsmonitor=false",
               "-c", "core.hooksPath=/dev/null", "-c", "color.ui=false", command, *flags, *args]
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_NO_LAZY_FETCH": "1", "GIT_OPTIONAL_LOCKS": "0"}
        try:
            p = subprocess.run(cmd, cwd=self.project, env=env, timeout=TIMEOUT,
                               stdin=subprocess.DEVNULL, capture_output=True)
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            raise db.NexusError(f"无法执行 git {command} 或命令超时：{exc}") from None
        if p.returncode:
            raise db.NexusError(f"git {command} 执行失败：{p.stderr.decode('utf-8', 'replace').strip()}")
        return p.stdout


def _patch(raw: bytes) -> list[dict]:
    lines = []
    old = new = None
    for row in io.BytesIO(raw):
        text = row.decode("utf-8", "replace").removesuffix("\n").removesuffix("\r")
        if match := HUNK.match(text):
            old, new = map(int, match.groups())
            lines.append(dict(kind="hunk", old=None, new=None, text=text))
        elif old is not None and text[:1] in ("+", "-", " "):
            kind = {"+": "add", "-": "del", " ": "ctx"}[text[0]]
            lines.append(dict(kind=kind, old=None if kind == "add" else old,
                              new=None if kind == "del" else new, text=text[1:]))
            old += kind != "add"
            new += kind != "del"
        if len(lines) > MAX_LINES:
            break
    return lines


def _tree(git: Git, head: str, rel: str) -> list[bytes]:
    raw = git._run("ls-tree", "-lz", head, "--", ":(literal)" + rel)
    return raw.partition(b"\t")[0].split()


def _safe(rel: str) -> bool:
    path = Path(rel)
    return bool(path.parts) and not path.anchor and ".." not in path.parts and path.as_posix() == rel


def _names(git: Git, manifest: dict | None, base: str) -> list[str]:
    """能看的文件只有这些：清单里的，base 不是 HEAD 时（全部改动）加上从 base 到清单的 head 之间提交过的。不接受请求里的其他路径。"""
    files = manifest["files"] if manifest else {}
    if base == "HEAD" or not manifest:
        return list(files)
    done = integrity._split(git._run("diff", "--name-only", "-z", "--no-renames", base, manifest["head"], *PATHSPEC))
    return sorted({*files, *done})


def _status(git: Git, manifest: dict, base: str, rel: str) -> str | None:
    """评审通过的内容相对 base 是新增、修改还是删除。两边都没有返回 None：之前的提交里新增、这一轮又删掉了。"""
    old = _tree(git, manifest["head"] if base == "HEAD" else base, rel)
    if manifest["files"].get(rel, "") is None or rel not in manifest["files"] and not _tree(git, manifest["head"], rel):
        return "删除" if old or base == "HEAD" else None
    return "修改" if old else "新增"


def _file(git: Git, rel: str, status: str, detail: bool, base: str = "HEAD") -> dict:
    path = git.project / rel
    out = dict(path=rel, status=status, binary=False, truncated=False, lines=[], added=0, removed=0)
    for parent in reversed(Path(rel).parents):
        folder = git.project / parent
        if folder.is_symlink() or folder.is_junction():
            return dict(out, truncated=True)
    try:
        info = path.lstat()
    except FileNotFoundError:
        info = None
    if info and stat.S_ISLNK(info.st_mode):
        target = os.fsencode(os.readlink(path)).decode("utf-8", "replace")
        return dict(out, added=1, lines=[dict(kind="add", old=None, new=1, text="符号链接 → " + target)])
    if info and (not stat.S_ISREG(info.st_mode) or info.st_size > MAX_BYTES):
        return dict(out, truncated=True)
    if status == "新增":
        if not info:
            return dict(out, truncated=True)
        # 支持 O_NOFOLLOW 的平台在打开时再防一次链接替换。
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(path, flags), "rb") as stream:
            if not os.path.samestat(info, os.fstat(stream.fileno())):
                return dict(out, truncated=True)
            data = stream.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            return dict(out, truncated=True)
        if b"\0" in data:
            return dict(out, binary=True)
        count = data.count(b"\n") + int(bool(data) and not data.endswith(b"\n"))
        if detail:
            for i, row in enumerate(io.BytesIO(data), 1):
                if i > MAX_LINES:
                    break
                text = row.decode("utf-8", "replace").removesuffix("\n").removesuffix("\r")
                out["lines"].append(dict(kind="add", old=None, new=i, text=text))
        return dict(out, added=count, truncated=count > MAX_LINES)

    before = _tree(git, base, rel)
    if before and (before[1] != b"blob" or int(before[3]) > MAX_BYTES):
        return dict(out, truncated=True)
    if before and before[0] == b"120000" and not info:
        return dict(out, removed=1, lines=[dict(kind="del", old=1, new=None, text="已删除符号链接")])
    options = ["--patch", "--unified=3"] if detail else []
    if base != "HEAD" and before and info and not git._run("ls-files", "-z", "--", ":(literal)" + rel):
        base = before[2].decode()  # 之前的提交里删掉、这一轮又加回来，还没进索引：和提交比会当成已删除，改为直接比两份内容
    raw = git._run("diff", "--no-renames", "--numstat", "-z", *options, base, "--", ":(literal)" + rel)
    if not raw:
        return out
    stats, _, patch = raw.partition(b"\0")
    added, removed, _ = stats.split(b"\t", 2)
    if added == b"-":
        return dict(out, binary=True)
    lines = _patch(patch) if detail else []
    return dict(out, added=int(added), removed=int(removed), lines=lines[:MAX_LINES], truncated=len(lines) > MAX_LINES)


def review(dbp: Path, repo: Git, task_id: str, path: str | None = None, scope: str = "all") -> dict:
    """scope 只对有任务目录的任务有区别（T-104）：all 从同步点 sync_commit 算起，round 只看还没提交的（这一轮）。"""
    if scope not in ("all", "round"):
        raise HTTPException(400, "scope 只能是 all 或 round")
    d = db.task_detail(dbp, task_id)
    task = d["task"]
    if task["status"] != "approve":
        raise HTTPException(409, "只有待人工确认的任务可以审查改动")
    manifest = commit._manifest(task)
    files = manifest["files"] if manifest else {}
    at = worktree.git_for(dbp, repo, task_id)
    git, base = ReviewGit(at.project, at.main, at.name, at.branch, at.sync), at.sync if at.sync and scope == "all" else "HEAD"
    try:
        if path is not None:
            rel = next((name for name in _names(git, manifest, base) if name == path), None)
            if rel is None or not _safe(rel) or (status := _status(git, manifest, base, rel)) is None:
                raise HTTPException(404, "评审清单里没有这个路径")
            result = _file(git, rel, status, True, base)
            return {k: result[k] for k in ("path", "status", "binary", "truncated", "lines")}

        preview = commit.preview(dbp, git, task_id)
        shown = {f["path"]: f["status"] for f in preview["files"]}
        if set(shown) != set(files) or not all(map(_safe, names := _names(git, manifest, base))):
            raise HTTPException(409, "评审清单有变化或含有无效路径，请刷新后重试")
        if base != "HEAD":
            shown = {rel: status for rel in names if (status := _status(git, manifest, base, rel))}
        rows = []
        for rel, status in shown.items():
            data = _file(git, rel, status, False, base)
            rows.append({k: data[k] for k in ("path", "status", "binary", "added", "removed")})
        current = db.task_detail(dbp, task_id)["task"]
        if current["status"] != "approve" or current["approve_manifest"] != task["approve_manifest"]:
            raise HTTPException(409, "评审清单有变化，请刷新后重试")
    except (OSError, ValueError) as exc:
        raise db.NexusError(f"读取改动失败：{exc}") from None
    approval = next((e for e in reversed(d["events"]) if e["action"] == "review_pass"), {})
    summary = next((n["body"] for n in reversed(d["notes"]) if n["kind"] == "summary"
                    and n["agent"] == approval.get("actor")), "")
    # 同一份内容被打回再通过时也要重新勾选。
    seed = integrity.dumps(manifest) + str(approval.get("id", "")) + (scope if at.sync else "")  # 两种范围的勾选各记各的
    extra = dict(scope=scope, branch=at.branch, since=at.sync) if at.sync else {}
    return dict(extra, files=rows, problems=preview["problems"], message=preview["message"],
                version=hashlib.sha256(seed.encode()).hexdigest()[:16], key=db.fmt_id(task["id"]),
                title=task["title"], implementers=task["implementers"], reviewer=approval.get("actor"), summary=summary)
