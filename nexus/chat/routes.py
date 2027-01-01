"""群聊 HTTP 接口（FastAPI APIRouter）；web.py 只调用 mount() 挂载（SPEC 第 12 节）。"""

from __future__ import annotations

import asyncio
import atexit
import dataclasses
import hashlib
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel

from nexus import exe, plans, spend
from nexus.actions import proposal
from nexus.auth import bearer
from nexus.chat import config, files
from nexus.chat.runner import Runner
from nexus.chat.store import HUMAN, SYSTEM, Store, now
from nexus.config import project_slug
from nexus.db import NexusError, me

PAGE = Path(__file__).parent.parent / "static" / "chat.html"
HOME = Path(__file__).resolve().parents[2]  # Nexus 安装目录（没设 NEXUS_DATA_DIR 时，数据目录是它旁边的 NexusData）


class MessageIn(BaseModel):
    text: str = ""
    reply_to: Any = None  # 原样接收，由 config.number 校验（不让 pydantic 把 "5"、5.0、true 转成整数）
    mode: str = "parallel"  # parallel（并行）| relay（接力）
    images: list[str] = []  # 粘贴的图片（base64），类型按文件头魔数判断


class Guard:
    """ASGI 中间件，管整个看板：所有请求的 Host 必须是 127.0.0.1 或 localhost 加本看板端口（防 DNS 重绑定）；会改变状态的请求（GET、HEAD
    以外）还必须带同样来源的 Origin（防其他网页向 127.0.0.1 发请求）；请求体总上限 = 张数 × 5 MB（图片按 base64 提交，再 ×4/3），另留 1 MB 给文字和 JSON，不接受分块传输。"""

    def __init__(self, app, port: int, chat: Chat):
        self.app, self.hosts, self.chat = app, {f"127.0.0.1:{port}", f"localhost:{port}"}, chat

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and (problem := self.problem(scope)):
            return await JSONResponse({"error": problem[1]}, status_code=problem[0])(scope, receive, send)
        await self.app(scope, receive, send)

    def problem(self, scope) -> tuple[int, str] | None:
        h = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        if h.get("host", "").lower() not in self.hosts:
            return 403, f"拒绝请求：Host 必须是 127.0.0.1 或 localhost 加看板端口（当前是 {h.get('host')!r}）。"
        if scope["method"] in ("GET", "HEAD"):
            return None
        by_key = "origin" not in h and bearer(scope) is not None  # 其他程序带专用密钥来的不要求 Origin（T-135）；带了 Origin 的照样核对
        if not by_key and h.get("origin", "").lower() not in {f"http://{x}" for x in self.hosts}:
            return 403, "拒绝请求：会改变状态的操作只接受本看板页面发起的请求（Origin 不符）。"
        size, count = h.get("content-length", "0"), self.chat.max_images
        limit = count * files.MAX_BYTES * 4 // 3 + 1024 * 1024
        if "transfer-encoding" in h or not (size.isascii() and size.isdigit()) or int(size) > limit:
            return 413, (f"请求太大（上限 {limit // 1048576} MB）：每条消息最多 {count} 张图片，每张不超过 {files.MAX_BYTES // 1048576} MB。")
        return None


class GroupIn(BaseModel):
    name: str = ""
    kind: str | None = None  # project（项目会话）| general（通用群）；省略时总入口为 general，其他看板为 project；显式 null 由路由拒绝


MAX_SESSIONS = 20  # 每个项目最多几个项目会话（不含项目群 main）


class Chat:
    """看板启动时就读好配置、为每个群建好工作线程，GET 接口一律没有副作用（不写配置、不建目录、不改状态）；看板退出时执行停止，不留孤儿子进程。
    项目群来自 chat.toml；项目会话（H5）和项目群一样在项目根目录只读运行，登记在数据目录的 chat-sessions/<项目键>.json，聊天记录在 <项目>/.nexus/chat/<id>.jsonl；
    通用群只在 Nexus 自己的看板（项目根目录 = 安装目录）里提供，登记在数据目录的 chat-groups.json，工作目录是数据目录的 chat-general/<id>/。"""

    def __init__(self, project: Path, data: files.Data, home: Path | None = None, board: Path | None = None):
        """board：这个看板的任务库，里面有 AI 的回复语言（T-153）；None = 中文。"""
        self.project, self.home, self.data, self.lock, self.board = project, home or HOME, data, threading.RLock(), board
        self.runners: dict[str, Runner | str] = {}  # 群 id → 工作线程；打不开的群 → 原因
        self.general = project.resolve() == self.home.resolve()
        key = hashlib.sha1(str(project.resolve()).casefold().encode()).hexdigest()[:8]  # 不同项目的 main 群不混在一起
        self.key = "-".join(filter(None, [project_slug(project)[:40], key]))  # 项目键：附件目录名和会话登记表的文件名
        self.files = {"general": files.Files(data.attachments, "general"), "project": files.Files(data.attachments, self.key)}
        self.raw, self.main, self.max_images, self.error = {}, "main", config.MAX_IMAGES, None
        if self.general and (note := data.migrate(self.home / "runtime" / "chat-general")):
            print(f"RelayTern 群聊：{note}", file=sys.stderr)
        try:
            self.raw = config.load(project)  # chat.toml 不存在时从 default.toml 复制生成：只在启动时
            cfg = config.parse(self.raw)
            self.main, self.max_images = cfg.group, cfg.max_images
        except NexusError as e:
            self.error = str(e)
            return
        for g in self.groups():
            self._open(g)

    def groups(self) -> list[dict]:
        """顺序：项目群 main、本项目的会话、通用群（只在总入口有）。"""
        sessions = [g for g in self.data.sessions(self.key) if g["id"] != self.main]
        return [{"id": self.main, "name": self.main, "kind": "project"}] + sessions + (self.data.groups() if self.general else [])

    def create(self, name: str, kind: str | None = None) -> dict:
        """新建通用群（总入口不传 kind 时）或项目会话（kind=project，其他看板只能建这种）。"""
        name = " ".join((name or "").split())
        if kind is None:  # 只有省略时才用默认值；显式传入的值（包括空串）必须是 project 或 general
            kind = "general" if self.general else "project"
        if kind not in ("project", "general"):
            raise NexusError("类型 kind 只能是 project（项目会话）或 general（通用群）。")
        if kind == "general" and not self.general:
            raise NexusError("通用群只在 RelayTern 自己的看板里提供；这里只能新建项目会话。")
        if not 0 < len(name) <= 30:
            raise NexusError("名称不能为空，最多 30 个字。")
        gid = config.group_id(name)
        with self.lock:
            groups, sessions = self.groups(), self.data.sessions(self.key)
            if dup := next((g for g in groups if g["id"].casefold() == gid or g["name"] == name), None):  # gid 都是小写；Windows 文件名不分大小写
                raise NexusError(f"已有同名的群或会话「{dup['name']}」（id={dup['id']}），请换个名字。")
            if kind == "project" and len(sessions) >= MAX_SESSIONS:
                raise NexusError(f"每个项目最多 {MAX_SESSIONS} 个会话，请先删除不用的会话再新建。")
            group = {"id": gid, "name": name, "kind": kind, "created_at": now()}
            if kind == "general":
                self._prepare(gid)  # 先建好目录再登记：建不了目录的群不会留在列表里
                self.data.save_groups(self.data.groups() + [group])
            else:
                self.data.save_sessions(self.key, sessions + [group])
            self._open(group)
        return group

    def delete(self, gid: str) -> None:
        """删除通用群或项目会话（项目群 main 不能删）：id 只取 URL 里的，校验格式后拼到固定根目录下（不用登记表里存的任何东西）；确认要删的都在各自的根目录内，
        停止它的调用，删除（目录里的链接只删链接本身），最后取消登记。失败时仍然登记着，可以重试。"""
        with self.lock:
            g = self.find(gid)
            if g["id"] == self.main:
                raise NexusError("项目群不能删除。")
            if not files.GENERAL_ID.fullmatch(gid):
                raise NexusError(f"群 id {gid!r} 格式不对（只能是小写字母、数字和 -，最多 40 个字符）。")
            att = self.files[g["kind"]].root
            if g["kind"] == "general":
                dirs = [(self.data.general, self.data.general / gid), (att, att / gid)]
            else:  # 项目会话：聊天记录、摘要、附件目录
                log = self.project / ".nexus" / "chat"
                dirs = [(log, log / f"{gid}.jsonl"), (log, log / f"{gid}.summary.json"), (att, att / gid)]
            if bad := next(((d, root) for root, d in dirs if not files.within(d, root)), None):
                raise NexusError(f"{bad[0]} 不在 {bad[1]} 之内，拒绝删除。")
            if isinstance(run := self.runners.pop(gid, None), Runner):
                run.stop(announce=False)
            for attempt in range(10):  # 刚结束的进程可能还占着文件，稍等重试
                try:
                    for _, d in dirs:
                        files.remove_tree(d)
                    break
                except OSError as e:
                    if attempt == 9:
                        raise NexusError(f"删除群的文件失败（{e}），群仍然保留，请稍后重试。") from None
                    time.sleep(0.3)
            if g["kind"] == "general":
                self.data.save_groups([x for x in self.data.groups() if x["id"] != gid])
            else:
                self.data.save_sessions(self.key, [x for x in self.data.sessions(self.key) if x["id"] != gid])

    def find(self, group: str = "") -> dict:
        """按 URL 里的 id 找已登记的群（省略时为项目群）：先校验格式，未登记的 id（包括路径）一律拒绝，不碰存储。"""
        with self.lock:
            if self.error:
                raise NexusError(f"群聊没有启动：{self.error}")
            gid = group or self.main
            if config.valid_id(gid) and (g := next((g for g in self.groups() if g["id"] == gid), None)):
                return g
            raise NexusError(f"群 {gid!r} 不存在。")

    def get(self, group: str = "") -> Runner:
        """只查找，不创建：每个群的工作线程都在启动时或新建群时建好。"""
        with self.lock:
            gid = self.find(group)["id"]
            if not isinstance(run := self.runners.get(gid), Runner):
                raise NexusError(run or f"群 {gid} 没有在启动时打开，请重启看板。")
            return run

    def _prepare(self, gid: str) -> Path:
        """通用群的空专用目录（gid 来自 group_id 或按格式过滤过的登记表）：成员在这里运行，聊天记录和摘要也在这里；git init 成独立的 git 根，codex、agy 不再向上加载其他目录的 AGENTS.md。"""
        cwd = self.data.general / gid
        if not (cwd / ".git").exists():
            program = exe.git(cwd, self.project, self.home)
            cwd.mkdir(parents=True, exist_ok=True)
            subprocess.run([program, "init", "-q"], cwd=cwd, capture_output=True, timeout=30, check=True)
        return cwd

    def _open(self, g: dict) -> None:
        """（启动时或新建群时）为一个群建好工作线程；打不开的群记下原因，访问时报错，不影响别的群。"""
        roots = (self.project, self.home)  # 项目根目录、Nexus 安装目录（加上群的工作目录）：解析出的可执行文件不能在其下
        try:
            if g["kind"] == "project":  # 项目群和项目会话：同一份 chat.toml 配置，只换群 id
                cfg, cwd = dataclasses.replace(config.parse(self.raw), group=g["id"]), self.project
                store = Store(self.project / ".nexus" / "chat" / f"{g['id']}.jsonl")
            else:
                cwd = self._prepare(g["id"])
                cfg = dataclasses.replace(config.parse(self.raw, "general"), group=g["id"])
                store = Store(cwd / f"{g['id']}.jsonl")
            self.runners[g["id"]] = Runner(cfg, store, cwd, roots, self.files[g["kind"]], self.data.root, self.board)
        except (NexusError, OSError, subprocess.SubprocessError) as e:
            self.runners[g["id"]] = f"群 {g['id']} 打不开：{e}"

    def shutdown(self) -> None:
        for runner in list(self.runners.values()):
            if isinstance(runner, Runner):
                runner.stop(announce=False)


def router(chat: Chat) -> APIRouter:
    r = APIRouter()

    def check(group: str = "") -> Runner:
        """所有 /api/chat/* 接口统一校验 ?group=（包括新建群）：未登记的 id 返回 400；只查找启动时建好的群，没有副作用。"""
        return chat.get(group)

    known = Depends(check)  # 依赖：已登记的群

    def message(run: Runner, m: dict) -> dict:
        item = {**m, "proposal": proposal(run, m)}
        item.pop("plan_check", None)  # 历史记录不可信，检查结果一律从原文计算。
        if (run.cfg.kind == "project" and isinstance(m.get("from"), str) and m["from"] not in (HUMAN, SYSTEM)
                and isinstance(m.get("text"), str) and (result := plans.check(m["text"]))):
            item["plan_check"] = result
        return item

    @r.get("/chat")
    def page() -> FileResponse:
        return FileResponse(PAGE, media_type="text/html; charset=utf-8")

    @r.get("/api/chat/state")
    def state(after: str = "0", run: Runner = known) -> dict:
        after = config.number(after, "续页游标 after", text=True)  # 0 到 2^53-1 的整数，否则 400
        members = [{"key": m.key, "name": m.name, "color": m.color, "aliases": list(m.aliases), "image": m.image,
                    "command": list(m.command), "timeout": m.timeout_sec, "model": spend.model(chat.data.root, m),  # 下一次调用会用的模型名（T-143）
                    "avatar": (chat.data.avatar(m.avatar) or (b"", ""))[1]} for m in run.cfg.members.values()]  # 头像类型，空 = 没有可用的头像
        return {"me": me(), "group": run.cfg.group, "kind": run.cfg.kind, "main": chat.main, "groups": chat.groups(), "general": chat.general,
                "project": chat.project.resolve().name, "members": members, "max_images": run.cfg.max_images, "workdir": str(run.project),
                "attachments": str(run.files.root / run.cfg.group), "everyone": list(run.cfg.everyone),
                "messages": [message(run, m) for m in run.store.all() if m["id"] > after], **run.state()}

    @r.post("/api/chat/messages")
    def post(body: MessageIn, run: Runner = known) -> dict:
        reply_to = None if body.reply_to is None else config.number(body.reply_to, "要回复的消息编号 reply_to")
        return run.post(body.text, reply_to, body.mode, files.decode(body.images, run.cfg.max_images))

    @r.get("/api/chat/files/{mid}/{name}")
    def image(mid: str, name: str, run: Runner = known) -> Response:
        data, ext = run.files.read(run.cfg.group, mid, name)
        return Response(data, media_type=files.TYPES[ext], headers={  # 类型按存储的扩展名，不让浏览器猜
            "X-Content-Type-Options": "nosniff", "Content-Security-Policy": "default-src 'none'", "Cache-Control": "private"})

    @r.get("/api/chat/avatars/{key}")
    def avatar(key: str, run: Runner = known) -> Response:  # 只按成员 key 取，文件名只来自 chat.toml；CSP 保证直接打开 SVG 时脚本不执行
        if key not in run.cfg.members or not (found := chat.data.avatar(run.cfg.members[key].avatar)):
            return JSONResponse({"error": "这个成员没有可用的头像（没配置、文件不存在或校验没通过）。"}, status_code=404)
        return Response(found[0], media_type=files.TYPES[found[1]], headers={"X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox", "Cache-Control": "private, max-age=60"})

    @r.post("/api/chat/groups")
    def create(body: GroupIn, _: Runner = known) -> dict:
        if "kind" in body.model_fields_set and body.kind is None:  # 显式传 null 不算省略：只有省略字段时才用看板的默认值
            raise NexusError("类型 kind 只能是 project（项目会话）或 general（通用群）。")
        return chat.create(body.name, body.kind)

    @r.delete("/api/chat/groups")
    def delete(group: str = "") -> dict:
        chat.delete(group)  # 群 id 只取 URL 里的（Chat.delete 校验格式和登记）；通用群和项目会话都走这里
        return {"ok": True}

    @r.post("/api/chat/{action}")
    def act(action: str, run: Runner = known) -> dict:
        ops = {"pause": lambda: run.set_paused(True), "resume": lambda: run.set_paused(False), "stop": run.stop}
        if action not in ops:
            raise NexusError(f"未知操作 {action!r}；只支持 {' / '.join(ops)}。")
        ops[action]()
        return run.state()

    @r.get("/api/chat/stream")
    async def stream(request: Request, run: Runner = known) -> StreamingResponse:
        async def events():
            yield "retry: 2000\ndata: hello\n\n"
            seen, idle = run.state()["version"], 0
            while not await request.is_disconnected():
                await asyncio.sleep(0.5)
                if (v := run.state()["version"]) != seen:
                    seen, idle = v, 0
                    yield "data: changed\n\n"
                elif (idle := idle + 1) >= 30:
                    idle = 0
                    yield ": ping\n\n"

        return StreamingResponse(events(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    return r


def mount(app: FastAPI, project: Path, port: int, board: Path | None = None) -> Chat:
    """看板启动时调用：检查数据目录（不合格时抛 NexusError，看板拒绝启动），迁移旧的通用群目录，读配置并建好每个群。"""
    root = os.environ.get("NEXUS_DATA_DIR", "").strip() or HOME.parent / "NexusData"
    chat = Chat(project, files.Data(root, HOME, project), board=board)
    app.add_middleware(Guard, port=port, chat=chat)  # 整个看板：Host / Origin 校验和请求体上限
    app.include_router(router(chat))
    app.router.on_shutdown.append(chat.shutdown)
    atexit.register(chat.shutdown)  # 兜底：没走 ASGI shutdown 的退出路径
    return chat
