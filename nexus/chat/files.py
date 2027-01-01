"""Nexus 数据目录与群聊图片附件（SPEC 第 12 节）。
数据目录 NEXUS_DATA_DIR（没设时取 Nexus 安装目录旁边的 NexusData）：chat-attachments/ 放附件，
chat-groups.json 是通用群登记表，chat-general/<id>/ 是通用群的工作目录，avatars/ 放成员头像。数据目录不在任何项目和群工作目录内，攻击者不可写，
所以这里只做格式校验和「路径在固定根目录内」的检查，不防范对数据目录的文件系统竞态。附件按文件头魔数判断类型，文件名全部由服务端生成。"""

from __future__ import annotations

import base64
import binascii
import contextlib
import json
import os
import re
import shutil
import stat
import uuid
from pathlib import Path

from nexus.chat.config import number, valid_id
from nexus.db import NexusError

MAX_BYTES = 5 * 1024 * 1024  # 每张不超过 5 MB；每条消息最多几张由 chat.toml 的 max_images 决定（1–10）
TYPES = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp", "gif": "image/gif", "svg": "image/svg+xml"}
SVG = re.compile(rb"(?:\xef\xbb\xbf)?\s*<(?:svg[\s>]|[?!].{0,4000}?<svg[\s>])", re.S)  # 只有头像可以是 SVG；附件不行（sniff 不认）
NAME = re.compile(r"[0-9a-f]{32}\.(png|jpg|webp|gif)")  # 服务端生成的文件名：uuid4().hex + 扩展名
GENERAL_ID = re.compile(r"[a-z0-9-]{1,40}")  # 通用群 id（config.group_id 生成的都符合）：删除群时只认这种格式
SAFE_PATH = re.compile(r"[A-Za-z0-9_.:\\/-]+")  # 交给 CLI 的路径只能有这些字符（可能经 .cmd 启动，cmd.exe 没有可利用的特殊字符）


def sniff(data: bytes) -> str | None:
    """按文件头魔数判断类型（不信任文件名和 Content-Type）；不是 PNG / JPEG / WEBP / GIF（例如 SVG、HTML）返回 None。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return "gif" if data[:6] in (b"GIF87a", b"GIF89a") else None


def decode(images: list[str], limit: int) -> list[tuple[bytes, str]]:
    """页面传来的 base64（可以带 data:…;base64, 前缀，其中声明的类型不采信）→ [(内容, 扩展名)]；超限或类型不对抛 NexusError。"""
    if len(images) > limit:
        raise NexusError(f"每条消息最多 {limit} 张图片，这次有 {len(images)} 张；请删掉几张再发。")
    out = []
    for i, text in enumerate(images, 1):
        if len(text) > MAX_BYTES * 4 // 3 + 1024:  # 按长度先挡掉，不解码明显超限的数据
            raise NexusError(f"第 {i} 张图片超过 5 MB 的上限，请压缩或截小一些再发。")
        try:
            data = base64.b64decode(text.rpartition(",")[2], validate=True)
        except (binascii.Error, ValueError):
            raise NexusError(f"第 {i} 张图片的数据无法解码（不是有效的 base64）。") from None
        if len(data) > MAX_BYTES:
            raise NexusError(f"第 {i} 张图片 {len(data) / 1048576:.1f} MB，超过 5 MB 的上限，请压缩或截小一些再发。")
        if (ext := sniff(data)) is None:
            raise NexusError(f"第 {i} 张不是 PNG、JPEG、WEBP 或 GIF 图片（按文件内容判断），已拒绝；SVG、HTML 等其他类型不能发送。")
        out.append((data, ext))
    return out


def _key(p: Path) -> tuple[str, ...]:
    return tuple(s.casefold() for s in Path(p).resolve().parts)


def within(path: Path, root: Path) -> bool:
    """path 是否就是 root 或在 root 之内：两边都 resolve 后逐段比较，大小写不敏感（链接、..、8.3 短名都先还原）。"""
    p, r = _key(path), _key(root)
    return p[:len(r)] == r


def remove_tree(d: Path) -> None:
    """删除目录树：里面的链接只删链接本身、不跟进去；只读文件（例如 git 生成的）先去掉只读再删。"""
    def retry(func, path, exc):
        if os.path.islink(path) or not os.path.lexists(path):
            raise exc
        os.chmod(path, stat.S_IWRITE)
        func(path)

    if os.path.lexists(d) and not os.path.isdir(d):
        os.unlink(d)  # 单个文件（项目会话的聊天记录、摘要）或指向文件的链接：只删它本身
    elif os.path.lexists(d):
        shutil.rmtree(d, onexc=retry)


def _ids(gid: str, mid: str) -> bool:
    return valid_id(gid) and number(mid, text=True) is not None  # 消息 id：URL 和目录名里的纯数字，0 到 2^53-1


class Files:
    """一个范围的附件：<数据目录>/chat-attachments/<scope>/<群 id>/<消息 id>/<uuid>.<扩展名>。
    scope：通用群为 general，项目群为 <项目名>-<项目路径的哈希>（不同项目的 main 群不会混在一起）。"""

    def __init__(self, attachments: Path, scope: str):
        self.root = Path(attachments).resolve() / scope

    def dir(self, gid: str, mid: int | str) -> Path:
        """群 id、消息 id 先按格式校验，再拼到固定根目录下，并确认在根目录内。"""
        d = self.root / gid / str(mid)
        if not (_ids(gid, str(mid)) and within(d, self.root)):
            raise NexusError("图片不存在。")
        return d

    def save(self, gid: str, mid: int, images: list[tuple[bytes, str]]) -> list[Path]:
        """写入一条消息的图片（文件独占新建），返回绝对路径；失败时删掉本次已建的文件。"""
        if not SAFE_PATH.fullmatch(str(self.root)):
            raise NexusError(f"附件目录 {self.root} 含有空格或特殊字符，不能安全地交给 CLI；请把 NEXUS_DATA_DIR 设在只含字母、数字和 _ . - 的路径下。")
        d, paths = self.dir(gid, mid), []
        d.mkdir(parents=True, exist_ok=True)
        try:
            for data, ext in images:
                paths.append(d / f"{uuid.uuid4().hex}.{ext}")
                with open(paths[-1], "xb") as f:
                    f.write(data)
        except BaseException:
            for p in paths:  # 这条消息不会写入：删掉本次新建的文件
                with contextlib.suppress(OSError):
                    p.unlink()
            raise
        return paths

    def read(self, gid: str, mid: str, name: str) -> tuple[bytes, str]:
        """读图接口：文件名必须完全符合 uuid.扩展名；内容再按魔数核对一次，类型以扩展名为准。"""
        if not NAME.fullmatch(name):
            raise NexusError("图片不存在。")
        try:
            with open(self.dir(gid, mid) / name, "rb") as f:
                data = f.read(MAX_BYTES + 1)
        except OSError:
            raise NexusError(f"图片 {name} 不存在。") from None
        ext = name.rpartition(".")[2]
        if sniff(data) != ext or len(data) > MAX_BYTES:
            raise NexusError(f"图片 {name} 的内容与类型不符，拒绝读取。")
        return data, ext

    def check(self, paths: tuple[Path, ...]) -> tuple[Path, ...]:
        """交给 CLI 的图片路径的专门校验（不走参数白名单）：调用方只传由消息记录里的服务端文件名重新拼出的路径（images.pick）；这里再确认它正好是 <附件目录>/<群 id>/<消息 id>/<uuid.扩展名>、只含安全字符。"""
        for p in paths:
            if (p.parent.parent.parent != self.root or not _ids(p.parent.parent.name, p.parent.name)
                    or not NAME.fullmatch(p.name) or not SAFE_PATH.fullmatch(str(p))):
                raise NexusError(f"图片路径 {p} 不是服务端生成的附件路径，或含有不安全的字符，拒绝交给 CLI。")
        return paths


class Data:
    """数据目录。启动时检查：它不能位于 Nexus 安装目录或任何已接入的项目之内，也不能反过来包含它们（已接入的项目 =
    本次的项目，加上用这个数据目录启动过看板的项目，记在 projects.json）；不符合时抛 NexusError，看板拒绝启动。"""

    def __init__(self, root: Path | str, home: Path, project: Path):
        if not Path(root).is_absolute():
            raise NexusError(f"NEXUS_DATA_DIR={root} 不是绝对路径；请改成绝对路径，例如 F:\\NexusData。")
        self.root = Path(root).resolve()
        self.attachments, self.general, self.avatars = (self.root / n for n in ("chat-attachments", "chat-general", "avatars"))
        from nexus import projects
        self.registry, self.sessions_dir = self.root / "chat-groups.json", self.root / "chat-sessions"
        known = [p for entry in projects.registry(self.root) if (p := projects.path_of(entry)) is not None]
        for what, p in [("RelayTern 安装目录", home), ("项目", project)] + [("已接入的项目", p) for p in known]:
            if within(self.root, p) or within(p, self.root):
                raise NexusError(f"RelayTern 数据目录 {self.root} 与{what} {Path(p).resolve()} 重叠（在它之内或包含它）："
                                 "群聊附件和群登记表不能放在任何项目里。请把 NEXUS_DATA_DIR 改到 RelayTern 安装目录和所有项目之外（例如 F:\\NexusData），然后重启看板。")
        self.root.mkdir(parents=True, exist_ok=True)
        if _key(project) not in {_key(p) for p in known}:
            projects.remember(self.root, project.resolve())

    @staticmethod
    def _load(path: Path) -> list:
        data = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
        return data if isinstance(data, list) else []

    @staticmethod
    def _dump(path: Path, data: list) -> None:
        """写到同目录的临时文件再替换：写到一半失败时原登记表不受影响。"""
        tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, path)
        finally:
            with contextlib.suppress(OSError):
                tmp.unlink(missing_ok=True)

    def avatar(self, name: str) -> tuple[bytes, str] | None:
        """成员头像 avatars/<name>（name 是 config 按 AVATAR 校验过的纯文件名）→ (内容, 扩展名)。没配置、不存在、真实路径不在
        avatars/ 里（链接指到了外面）、超过 5 MB、内容与扩展名不符时返回 None，页面显示字母头像。"""
        try:
            path, ext = (self.avatars / name).resolve(strict=True), name.rpartition(".")[2].lower()
            if self.avatars not in path.parents or path.stat().st_size > MAX_BYTES:
                return None
            data = path.read_bytes()
        except (OSError, RuntimeError):  # RuntimeError：Python 3.12 遇到循环链接
            return None
        return (data, ext) if ("svg" if SVG.match(data) else sniff(data)) == ext else None

    def groups(self, path: Path | None = None) -> list[dict]:
        """登记表（默认 chat-groups.json）里的通用群（id、name、kind、created_at）；id 不符合通用群格式的条目一律忽略。"""
        return [g for g in self._load(path or self.registry) if isinstance(g, dict) and g.get("kind") == "general"
                and isinstance(g.get("id"), str) and GENERAL_ID.fullmatch(g["id"]) and valid_id(g["id"])
                and isinstance(g.get("name"), str)]

    def save_groups(self, groups: list[dict]) -> None:
        self._dump(self.registry, groups)

    def sessions(self, key: str) -> list[dict]:
        """项目会话登记表 chat-sessions/<项目键>.json（项目键由看板按项目路径生成）：读不了或格式不对时当作空表；id 不合格的条目忽略。"""
        try:
            found = self._load(self.sessions_dir / f"{key}.json")
        except (OSError, ValueError):
            return []
        return [g for g in found if isinstance(g, dict) and g.get("kind") == "project" and isinstance(g.get("id"), str)
                and GENERAL_ID.fullmatch(g["id"]) and valid_id(g["id"]) and isinstance(g.get("name"), str)]

    def save_sessions(self, key: str, sessions: list[dict]) -> None:
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        self._dump(self.sessions_dir / f"{key}.json", sessions)

    def migrate(self, old: Path) -> str | None:
        """一次性迁移旧位置 <安装目录>/runtime/chat-general：登记表和各群的聊天记录、摘要（.git 启动时重新建）；新登记表已经存在就不再迁移。旧目录保留不删，返回给用户的提示（旧目录可以手动删除）。"""
        if not old.is_dir() or self.registry.exists():
            return None
        groups = self.groups(old / "groups.json")
        for g in groups:
            (dst := self.general / g["id"]).mkdir(parents=True, exist_ok=True)
            for name in (f"{g['id']}.jsonl", f"{g['id']}.summary.json"):
                if (src := old / g["id"] / name).is_file() and not src.is_symlink():
                    shutil.copyfile(src, dst / name)
        self.save_groups(groups)
        return f"已把旧的通用群数据（{len(groups)} 个群）从 {old} 迁移到 {self.root}；旧目录保留没删，确认无误后可以手动删除。"
