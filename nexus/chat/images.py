"""群聊图片随引用发送（T-029）：交给成员的图片 = 触发消息自己的图片，加上它回复的（reply_to）、正文里 #编号 引用的
本群里人发的带图消息的图片（引用来的每次最多 LIMIT 张，按消息从新到旧取）。只认人发的消息：触发消息或被引用的消息是 AI
或系统发的都不算。图片编号 #消息号-第几张，例如 #41-1。

路径一律由消息记录里的服务端文件名重新拼出：<附件目录>/<本群 id>/<消息 id>/<uuid.扩展名>，文件名必须符合 files.NAME，
再经 files.check 校验，不依赖看板进程的内存（重启后照样能用）。群 id 取本群自己的，不能跨群引用；正文只用来找消息编号，
里面的任何文字都不会被当成路径。文件不存在（或记录里的文件名不合格）时只在提示词里说明「[图片 #41-1 已不存在]」。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from nexus.chat.files import NAME, Files
from nexus.chat.store import HUMAN, Store
from nexus.db import NexusError

REF = re.compile(r"(?<![\w#])#(\d{1,16})(?!\w)", re.A)  # 正文里的 #编号（「看 #41的图」算；abc#1、##1、#1a 不算）
LIMIT = 4  # 引用来的图片每次最多几张（触发消息自己的图片不算在内）


def names(m: dict) -> list:
    """消息记录里的附件文件名（历史记录可能被改：不是列表时当作没有图片）；第 i 张的编号是 #消息号-i。"""
    return m["images"] if isinstance(m.get("images"), list) else []


def tags(m: dict) -> str:
    """历史和摘要里的图片标记：[图片 #41-1] [图片 #41-2]（只写编号，不放图片内容和路径）。"""
    return " ".join(f"[图片 #{m['id']}-{i}]" for i in range(1, len(names(m)) + 1))


@dataclass(frozen=True)
class Picked:
    paths: tuple[Path, ...] = ()  # 交给 CLI 的路径（每个都经过 files.check）
    seen: tuple[str, ...] = ()  # 与 paths 一一对应的编号，例如 "41-1"
    missing: tuple[str, ...] = ()  # 文件已不存在的编号
    omitted: int = 0  # 引用来的图片超过 LIMIT 张时省略的张数


def _path(files: Files, gid: str, mid: int, name) -> Path | None:
    """由服务端文件名重新拼出附件路径并校验；文件名不合格、文件不存在时返回 None。"""
    if not (isinstance(name, str) and NAME.fullmatch(name)):
        return None
    try:
        path = files.dir(gid, mid) / name
        return files.check((path,))[0] if path.is_file() else None
    except NexusError:
        return None


def pick(store: Store, files: Files | None, gid: str, trigger: int) -> Picked:
    """这一轮交给成员的图片：触发消息自己的，再加上被引用的（同一条消息只算一次，从新到旧最多 LIMIT 张）。"""
    msg = store.get(trigger)
    if files is None or msg is None or msg["from"] != HUMAN:
        return Picked()
    ids = {msg.get("reply_to"), *(int(n) for n in REF.findall(str(msg.get("text") or "")))} - {None, msg["id"]}
    refs = sorted((m for m in map(store.get, ids) if m and m["from"] == HUMAN and names(m)), key=lambda m: -m["id"])
    wanted = [(m["id"], i, n) for m in refs for i, n in enumerate(names(m), 1)]
    paths, seen, missing = [], [], []
    for mid, i, name in [(msg["id"], i, n) for i, n in enumerate(names(msg), 1)] + wanted[:LIMIT]:
        if path := _path(files, gid, mid, name):
            paths.append(path)
            seen.append(f"{mid}-{i}")
        else:
            missing.append(f"{mid}-{i}")
    return Picked(tuple(paths), tuple(seen), tuple(missing), max(len(wanted) - LIMIT, 0))


def note(p: Picked, image: str) -> str:
    """提示词里关于图片的说明；image 是成员的 image 设置（none / arg / path）。"""
    lines = []
    if p.paths:
        what = f"这条消息带了 {len(p.paths)} 张图片（{'、'.join('#' + s for s in p.seen)}，编号 = 消息号-第几张，可能来自被引用的消息）"
        lines.append({"none": f"[{what}，你看不到]", "arg": f"{what}，已按这个顺序随这条消息一起附上。",
                      "path": f"{what}，请用 Read 工具查看（只读下面这几个文件）：\n"
                              + "\n".join(f"- #{s} {path}" for s, path in zip(p.seen, p.paths))}[image])
    if p.omitted:
        lines.append(f"[引用的图片超过 {LIMIT} 张，只附上了最新的 {LIMIT} 张，省略了 {p.omitted} 张]")
    return "\n".join(lines + [f"[图片 #{s} 已不存在]" for s in p.missing])
