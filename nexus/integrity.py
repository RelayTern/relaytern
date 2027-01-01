"""评审通过与最终提交内容的绑定（SPEC 第 5 节 T6、T8）。

T6 评审通过时记下改动清单：{"head": HEAD, "files": {路径: blob 哈希，删除的文件为 null}}；
T8 点「完成」时，拿已提交的 HEAD 逐个文件核对清单，列出所有不一致的路径和原因。
只执行只读 git 命令（diff、ls-files、hash-object 不带 -w、rev-parse、merge-base、cat-file blob），复用 Git._run 的调用方式。
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

from nexus.db import NexusError
from nexus.gitops import PATHSPEC, Git

UNREADABLE = "unreadable"
LIST_MAX = 50
CHUNK = 100  # 每次 git 调用最多带的路径数（Windows 命令行长度有限）
NO_MANIFEST = "评审通过时没有记录清单"
BAD_HISTORY = "提交历史和评审通过时对不上"
EXTRA = "评审通过时没有这处改动"
HIDDEN = "任务分支改了 .nexus/ 里的文件，评审时看不到"


class Mismatch(NexusError):
    """完成时核对不一致：items = [{path, reason}]（path 为空表示整体原因）。"""

    def __init__(self, message: str, items: list[dict]):
        super().__init__(message)
        self.items = items

    def payload(self) -> dict:
        """409 响应体：中文 detail + 最多 50 条 mismatch，超出部分写明还有几个。"""
        more = max(0, len(self.items) - LIST_MAX)
        return {"detail": str(self), "mismatch": self.items[:LIST_MAX], "more": more}


def _split(raw: bytes) -> list[str]:
    return [p for p in raw.decode("utf-8", "replace").split("\0") if p]


def _batch(git: Git, prefix: tuple[str, ...], args: list[str]) -> list[str] | None:
    """一次 git 调用处理一批参数，每个参数输出一行；失败或行数不符时返回 None（由调用方逐个重试）。
    OSError（如 Windows 命令行过长导致进程启动失败）同样算失败，进入逐个重试。"""
    try:
        lines = git._text(*prefix, *args).splitlines()
    except (NexusError, OSError):
        return None
    return [s.strip() for s in lines] if len(lines) == len(args) else None


def _each(git: Git, prefix: tuple[str, ...], args: list[str]) -> list[str | None]:
    out: list[str | None] = []
    for i in range(0, len(args), CHUNK):
        chunk = args[i:i + CHUNK]
        got = _batch(git, prefix, chunk)
        out += got if got is not None else [(_batch(git, prefix, [a]) or [None])[0] for a in chunk]
    return [s or None for s in out]


def _blob_hash(data: bytes, head: str) -> str:
    h = hashlib.sha256() if len(head) == 64 else hashlib.sha1()  # 仓库对象格式与 HEAD 哈希长度一致
    h.update(b"blob %d\0" % len(data))
    h.update(data)
    return h.hexdigest()


def _link_blob(path: Path, head: str) -> str:
    """符号链接：git add 存的是链接目标路径的文本（不跟随链接读目标内容），按 Git 的 blob 格式自己算哈希。"""
    try:
        target = os.fsencode(os.readlink(path).replace("\\", "/") if os.name == "nt" else os.readlink(path))
    except OSError:
        return UNREADABLE
    return _blob_hash(target, head)


def _kind(path: Path) -> str | None:
    """"link" / "file" / None（其他类型或探测失败）。探测抛 OSError（如 PermissionError）时对同一路径再试一次；
    重试仍失败才返回 None（该文件记为 unreadable，不影响其余文件）。"""
    for _ in range(2):
        try:
            return "link" if path.is_symlink() else "file" if path.is_file() else None
        except OSError:
            pass
    return None


def _hashes(git: Git, rels: list[str], head: str) -> list[str]:
    """按路径应用 .gitattributes 转换后的 blob 哈希（与 git add 存入的一致）；不带 -w，不写对象库。"""
    kinds = {r: _kind(git.project / r) for r in rels}
    links = {r: _link_blob(git.project / r, head) for r in rels if kinds[r] == "link"}
    ok = [r for r in rels if kinds[r] == "file"]
    got = {**dict(zip(ok, _each(git, ("hash-object", "--"), ok))), **links}
    return [got.get(r) or UNREADABLE for r in rels]


def manifest(git: Git) -> dict:
    """生成当前工作区相对 HEAD 的改动清单（排除 .nexus/ 和被忽略的文件）。"""
    head = git.head()
    files: dict[str, str | None] = {}
    parts = _split(git._run("diff", "HEAD", "--name-status", "-z", "--no-renames", *PATHSPEC))
    for status, rel in zip(parts[0::2], parts[1::2]):
        files[rel] = None if status.startswith("D") else ""
    for rel in git.untracked():
        files[rel] = ""
    present = [rel for rel, value in files.items() if value is not None]
    files.update(zip(present, _hashes(git, present, head)))
    return {"head": head, "files": dict(sorted(files.items()))}


def dumps(m: dict) -> str:
    return json.dumps(m, ensure_ascii=False, sort_keys=True)


def _reason(git: Git, head: str, want: str | None, got: str | None) -> str | None:
    if want == got:
        return None
    if want is None:
        return "评审通过时已删除，提交里仍然存在"
    if want == UNREADABLE:
        return "评审通过时无法读取这个文件，无法核对"
    if got is None:
        return "评审通过时有这个文件，提交里没有"
    # 索引里已有 CRLF 时，git add 可能保留原样，而评审时 hash-object 已转为 LF。
    if got != UNREADABLE:
        try:
            data = git._run("cat-file", "blob", got)
        except (NexusError, OSError):
            pass  # 读不到提交内容时保留原来的不一致报告
        else:
            if b"\0" not in data and _blob_hash(data.replace(b"\r\n", b"\n"), head) == want:
                return None
    return "提交的内容和评审通过时不一致"


def verify(git: Git, raw: str | None, head: str) -> list[dict]:
    """拿提交 head 核对清单，返回 [{path, reason}]；全部一致时返回空列表。"""
    if not raw:
        return [{"path": "", "reason": NO_MANIFEST}]
    try:
        m = json.loads(raw)
        base, files = str(m["head"]), dict(m["files"])
    except (ValueError, KeyError, TypeError):
        return [{"path": "", "reason": NO_MANIFEST}]
    try:
        git._run("merge-base", "--is-ancestor", base, head)
    except NexusError:
        return [{"path": "", "reason": BAD_HISTORY}]
    rels = sorted(files)
    blobs = _each(git, ("rev-parse",), [f"{head}:{rel}" for rel in rels])  # 提交 H 里的对象哈希；不存在为 None
    out = [{"path": rel, "reason": r} for rel, got in zip(rels, blobs) if (r := _reason(git, head, files[rel], got))]
    changed = _split(git._run("diff", "--name-only", "-z", "--no-renames", base, head, *PATHSPEC))
    out += [{"path": rel, "reason": EXTRA} for rel in sorted(set(changed) - set(files))]
    if sync := getattr(git, "sync", None):  # 任务分支（T-106）：上面都不看 .nexus/，合并却会把它带进目标分支。除了任务文档都列出来
        rules = _split(git._run("diff", "--name-only", "-z", "--no-renames", sync, head, "--", ".nexus", ":(exclude).nexus/tasks"))
        out += [{"path": rel, "reason": HIDDEN} for rel in rules]
    return out


def drift(git: Git, raw: str) -> list[str]:
    """现在的内容和清单 raw 有哪些地方对不上；空列表就是评审通过的那份（评审时读不了的文件也算对不上）。
    任务目录里已经提交的（T-106）拿提交核对：提交本身不改变内容，测试结果继续有效。"""
    want, now = json.loads(raw), manifest(git)
    old, new = want["files"], now["files"]
    if git.sync and now["head"] != want["head"] and not new:
        return [i["path"] or i["reason"] for i in verify(git, raw, now["head"])]
    out = [] if now["head"] == want["head"] else [f"HEAD（{want['head'][:12]} → {now['head'][:12]}）"]
    return out + [r for r in sorted({*old, *new}) if old.get(r, 0) != new.get(r, 0) or old.get(r) == UNREADABLE]


def forked(git: Git, raw: str) -> bool:
    """任务目录里已经提交、但和评审通过的不一致（T-106）：没法再测，由人决定是否「仍然完成」。"""
    return bool(git.sync) and git.head() != json.loads(raw)["head"] and not git.dirty() and bool(drift(git, raw))


def describe(items: list[dict]) -> str:
    """done_unverified 事件 detail：列出全部不一致的路径（不截断；50 条上限只用于 409 响应）。"""
    return "；".join(f"{i['path'] or '（整体）'}：{i['reason']}" for i in items)
