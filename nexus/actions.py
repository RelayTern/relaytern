"""仅向看板提供审批和导入入口。请求只携带消息编号及预览凭据，参数从原消息重取。"""

import hmac
import json
import re
import secrets
from pathlib import Path
from typing import Literal

from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict, StrictBool

from nexus import db, plans, projects, reply
from nexus.auto import starter, usage
from nexus.chat.config import number
from nexus.chat.store import HUMAN, SYSTEM

_PREVIEW_KEY = secrets.token_bytes(32)  # 只在看板进程内，群聊记录本身不能生成有效的审批凭据。
GUIDE = """
- 人要求新建项目时只能提议，不能执行。请单独回复一个 JSON 对象，格式为
  {"action":"create_project","name":"项目名","path":"完整绝对路径（用正斜杠）","template":"default"}。
  缺少名称或完整路径请先询问，平台会展示审批卡片，人批准后由后端执行。
""" + plans.FORMAT
GUIDE_EN = GUIDE.replace(plans.FORMAT, reply.FORMAT_EN)  # AI 用英文回复的项目：方案的格式说明和示例用英文


class Confirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmed: StrictBool
    token: str


class Create(Confirmation):
    lang: reply.Lang = "zh"  # 批准时的界面语言，也是新项目 AI 的回复语言（T-153）


class Import(Confirmation):  # H6b：实现方只能是 Claude / Codex，自动开工默认不勾；多余字段仍然拒绝
    implementer: Literal["claude", "codex"] = "claude"
    auto_start: StrictBool = False


def _token(group: str, msg: dict, preview: dict) -> str:
    source = [group, msg["id"], msg["from"], msg.get("timestamp"), msg["text"], preview]
    return hmac.digest(_PREVIEW_KEY, json.dumps(source, sort_keys=True).encode(), "sha256").hex()


def _unique(pairs):
    if len(pairs) != len(dict(pairs)):
        raise ValueError
    return dict(pairs)


def proposal(run, msg: dict) -> dict | None:
    if run.cfg.kind != "project":
        return None
    sender, text = msg.get("from"), msg.get("text")
    if (not isinstance(sender, str) or sender in (SYSTEM, HUMAN) or sender not in run.cfg.members
            or not isinstance(text, str) or "create_project" not in text):
        return None
    text = text.strip()
    if fence := re.fullmatch(r"```(?:json)?\s*\n(.*)\n```", text, re.S):
        text = fence[1]
    try:
        obj = json.loads(text, object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        return None
    if (not isinstance(obj, dict) or set(obj) != {"action", "name", "path", "template"}
            or obj["action"] != "create_project"
            or not all(isinstance(v, str) and v.strip() == v and v and v.isprintable() for v in obj.values())):
        return None
    card = {**obj, "steps": projects.STEPS}
    return {**card, "token": _token(run.cfg.group, msg, card)}


def mount(app: FastAPI, path: Path) -> None:
    chat = app.state.chat

    def source(group: str, mid: str):
        run = chat.get(group)
        if run.cfg.kind != "project":
            raise db.NexusError("只有项目群可以新建项目、预览方案或导入任务。")
        msg = run.store.get(number(mid, "消息编号", text=True))
        if (not msg or not isinstance(msg.get("from"), str) or msg["from"] == SYSTEM
                or not isinstance(msg.get("text"), str)):
            raise db.NexusError("找不到可用的原消息，请刷新群聊。")
        return run, msg

    def check(body, preview):
        if not body.confirmed or not preview or not hmac.compare_digest(body.token.encode(), preview["token"].encode()):
            raise db.NexusError("尚未确认或原消息已变化，请刷新并重新确认。")

    @app.post("/api/chat/messages/{mid}/create_project")
    def approve(mid: str, body: Create, group: str = ""):
        run, msg = source(group, mid)
        card = proposal(run, msg)
        check(body, card)
        try:
            result = projects.create_project(chat.data.root, msg["from"], card["name"], card["path"], card["template"], lang=body.lang)
        except db.NexusError as e:
            run.system(f"新建项目失败：{e}", msg["id"])
            raise
        if hub := getattr(app.state, "hub", None):  # 总入口自己的群聊：现在就启动。项目看板里批准的由总入口巡查时启动
            projects.adopt(hub)
        run.system(f"「{card['name']}」{result}", msg["id"])
        return {"result": result}

    def plan(group: str, mid: str):
        run, msg = source(group, mid)
        data = {"project": str(chat.project), "tasks": plans.parse(msg["text"], reply.words(path)["manual"])}
        return f"{run.cfg.group}#{msg['id']}", {**data, "token": _token(run.cfg.group, msg, data)}

    @app.get("/api/chat/messages/{mid}/plan")
    def preview(mid: str, group: str = ""):
        return {**plan(group, mid)[1], "usage": usage.snapshot(chat.data.root)}

    @app.post("/api/chat/messages/{mid}/import")
    def confirm(mid: str, body: Import, group: str = ""):
        origin, data = plan(group, mid)
        check(body, data)
        make = lambda: plans.import_tasks(path, data["tasks"], origin)  # noqa: E731
        if not body.auto_start:
            return {"ids": make()}
        return {"ids": starter.mark(getattr(app.state, "auto", None), body.implementer, make)}  # 与新建表单同一套校验和锁
