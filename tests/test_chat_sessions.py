"""H5 项目内多会话：每个项目可以新建多个项目会话（kind=project），和项目群 main 一样在项目根目录只读运行。
会话登记在数据目录的 chat-sessions/<项目键>.json，聊天记录在 <项目>/.nexus/chat/<会话 id>.jsonl，附件在项目的附件目录下。
三家 CLI 用 tests/fake_cli.py 模拟（test_chat.py 的 fake_clis）；数据目录用 conftest 的 nexus_data。"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from nexus import actions, db, projects, web
from nexus import config as nx_config
from nexus.chat import config, files as files_mod, routes
from nexus.chat.store import HUMAN
from nexus.db import NexusError

from .conftest import board
from .test_chat import BAD_GROUPS, ai, fake_clis, fake_data, open_chat, settle, to_toml  # noqa: F401（fake_clis 是 fixture）
from .test_chat_images import PNG, b64, chat_board, link_dir, tree
from .test_project_actions import PLAN, fake_init, write_root  # noqa: F401（fake_init 是 fixture）


def project_chat(repo: Path, nexus_data: Path, tmp_path: Path) -> routes.Chat:
    """普通项目的看板（项目根目录不是 Nexus 安装目录）：没有通用群。"""
    (repo / ".nexus").mkdir(exist_ok=True)
    (repo / ".nexus" / "chat.toml").write_text(to_toml(fake_data()), encoding="utf-8")
    (home := tmp_path / "nexus-home").mkdir(exist_ok=True)
    return open_chat(repo, nexus_data, home=home)


def registry(nexus_data: Path, chat: routes.Chat) -> Path:
    return nexus_data / "chat-sessions" / f"{chat.key}.json"


def project_board(repo: Path, dbp: Path) -> nx_config.Config:
    (repo / ".nexus").mkdir(exist_ok=True)
    (repo / ".nexus" / "chat.toml").write_text(to_toml(fake_data()), encoding="utf-8")
    assert repo.resolve() != routes.HOME
    return nx_config.Config(project=repo, db=dbp, agent=None, stale_min=45, web_port=8765)


# ---------- 新建 ----------

def test_create_session_name_rules_conflicts_and_limit(repo, nexus_data, tmp_path):
    chat = project_chat(repo, nexus_data, tmp_path)
    try:
        s = chat.create("  接口  设计 ")  # 不传 kind：非总入口默认 project
        assert s == {"id": config.group_id("接口 设计"), "name": "接口 设计", "kind": "project", "created_at": s["created_at"]}
        for name, kind, why in ((" ", None, "不能为空"), ("长" * 31, None, "最多 30"), ("main", None, "已有同名"),
                                ("MAIN", "project", "已有同名"), ("接口 设计", None, "已有同名"),
                                ("闲聊", "general", "只在 RelayTern 自己的看板"), ("闲聊", "bogus", "kind 只能是"),
                                ("闲聊", "", "kind 只能是")):  # 显式传空串不套用默认值
            with pytest.raises(NexusError, match=why):
                chat.create(name, kind)
        assert chat.create("长" * 30, "project")["name"] == "长" * 30
        for i in range(18):
            chat.create(f"话题 {i}")
        assert len(chat.groups()) == 21  # main + 20 个会话
        with pytest.raises(NexusError, match="每个项目最多 20 个会话"):
            chat.create("第二十一个")
        assert len(chat.data.sessions(chat.key)) == 20 and "第二十一个" not in json.dumps(chat.groups(), ensure_ascii=False)
        assert [g["kind"] for g in chat.groups()] == ["project"] * 21 and chat.groups()[0] == {"id": "main", "name": "main", "kind": "project"}
    finally:
        chat.shutdown()


def test_hub_default_is_general_and_order_is_main_sessions_general(repo, nexus_data):
    (repo / ".nexus").mkdir()
    (repo / ".nexus" / "chat.toml").write_text(to_toml(fake_data()), encoding="utf-8")
    chat = open_chat(repo, nexus_data)  # 总入口：项目根目录 = Nexus 安装目录
    try:
        g = chat.create("闲聊")  # 不传 kind：和原来一样建通用群
        assert g["kind"] == "general" and (nexus_data / "chat-general" / g["id"] / ".git").is_dir()
        s = chat.create("话题", "project")
        assert s["kind"] == "project" and not (nexus_data / "chat-general" / s["id"]).exists()
        with pytest.raises(NexusError, match="已有同名"):  # 和通用群也不能重名
            chat.create("闲聊", "project")
        with pytest.raises(NexusError, match="kind 只能是"):  # 显式传空串：不当作省略，不建通用群
            chat.create("空类型", "")
        assert [(x["id"], x["kind"]) for x in chat.groups()] == [("main", "project"), (s["id"], "project"), (g["id"], "general")]
        assert [x["id"] for x in json.loads((nexus_data / "chat-groups.json").read_text(encoding="utf-8"))] == [g["id"]]
        assert [x["id"] for x in json.loads(registry(nexus_data, chat).read_text(encoding="utf-8"))] == [s["id"]]
    finally:
        chat.shutdown()


def test_session_id_cannot_match_main_ignoring_case(repo, nexus_data, tmp_path):
    (repo / ".nexus").mkdir()
    (repo / ".nexus" / "chat.toml").write_text(to_toml(fake_data(group="Talk")), encoding="utf-8")
    (home := tmp_path / "nexus-home").mkdir()
    chat = open_chat(repo, nexus_data, home=home)
    try:
        with pytest.raises(NexusError, match="已有同名"):  # 会话 id talk 和项目群 Talk 的记录文件在 Windows 上是同一个
            chat.create("talk")
        assert [g["id"] for g in chat.groups()] == ["Talk"]
    finally:
        chat.shutdown()


def test_routes_kind_rules(repo, dbp, monkeypatch, nexus_data):
    with board(web.create_app(project_board(repo, dbp))) as c:  # 非总入口：只能建项目会话
        assert c.post("/api/chat/groups", json={"name": "通用", "kind": "general"}).status_code == 400
        for kind in ("", "Project", "other", None):  # 显式传入的值（包括 null）只接受 project / general，不写登记表
            res = c.post("/api/chat/groups", json={"name": "话题", "kind": kind})
            assert res.status_code == 400 and "kind 只能是" in res.json()["error"], kind
        assert c.get("/api/chat/state").json()["groups"] == [{"id": "main", "name": "main", "kind": "project"}]
        assert not (nexus_data / "chat-sessions").exists()
        s = c.post("/api/chat/groups", json={"name": "话题"}).json()  # 省略 kind：非总入口默认 project
        assert s["kind"] == "project"
        state = c.get("/api/chat/state", params={"group": s["id"]}).json()
        assert state["kind"] == "project" and state["group"] == s["id"] and state["main"] == "main" and state["general"] is False
        assert [g["id"] for g in state["groups"]] == ["main", s["id"]]
        assert os.path.samefile(state["workdir"], repo)


def test_hub_route_rejects_explicit_null_kind_but_defaults_when_omitted(repo, dbp, monkeypatch, nexus_data):
    with board(web.create_app(chat_board(repo, dbp, monkeypatch))) as c:  # 总入口
        for body in ({"name": "闲聊", "kind": None}, {"name": "闲聊", "kind": ""}):  # 显式 null / 空串不算省略，不建通用群
            res = c.post("/api/chat/groups", json=body)
            assert res.status_code == 400 and "kind 只能是" in res.json()["error"], body
        assert c.get("/api/chat/state").json()["groups"] == [{"id": "main", "name": "main", "kind": "project"}]
        assert not (nexus_data / "chat-groups.json").exists() and not (nexus_data / "chat-general" / config.group_id("闲聊")).exists()
        g = c.post("/api/chat/groups", json={"name": "闲聊"}).json()  # 省略 kind：总入口和原来一样建通用群
        assert g["kind"] == "general" and [x["kind"] for x in c.get("/api/chat/state").json()["groups"]] == ["project", "general"]


# ---------- 工作线程 ----------

def test_session_runner_runs_in_project_root_with_own_store(repo, nexus_data, tmp_path):
    chat = project_chat(repo, nexus_data, tmp_path)
    try:
        sid = chat.create("话题")["id"]  # 新建后立即可用，不用重启
        run, main = chat.get(sid), chat.get()
        assert run.cfg.kind == "project" and run.cfg.group == sid and run.project == repo
        assert run.store.path == repo / ".nexus" / "chat" / f"{sid}.jsonl"
        assert run.files is chat.files["project"] and run.cfg.members.keys() == main.cfg.members.keys()
        msg = run.post("@所有人 工作目录")
        replies = ai(settle(run))
        assert len(replies) == 3 and all(os.path.samefile(m["text"].split("工作目录=", 1)[1].strip(), repo) for m in replies)
        assert (repo / ".nexus" / "chat" / f"{sid}.jsonl").is_file() and main.store.all() == []
        assert actions.GUIDE in run._prompt(run.cfg.members["codex"], msg["id"], {"upto": 0, "text": ""})  # GUIDE 同样注入
    finally:
        chat.shutdown()


def test_sessions_restored_after_restart_and_broken_one_isolated(repo, nexus_data, tmp_path):
    chat = project_chat(repo, nexus_data, tmp_path)
    try:
        a, b = chat.create("话题甲")["id"], chat.create("话题乙")["id"]
        chat.get(a).store.append(HUMAN, "甲的记录")
    finally:
        chat.shutdown()
    reg = registry(nexus_data, chat)
    assert files_mod.within(reg, nexus_data) and not files_mod.within(reg, repo)  # 登记表在数据目录，不在项目里
    assert re.fullmatch(r"repo-[0-9a-f]{8}\.json", reg.name)
    (repo / ".nexus" / "chat" / f"{b}.jsonl").mkdir(parents=True)  # 聊天记录读不了：这个会话打不开，不影响别的群
    entries = json.loads(reg.read_text(encoding="utf-8"))
    reg.write_text(json.dumps(entries + [{"id": "../x", "name": "x", "kind": "project"}, {"id": "main", "name": "m", "kind": "project"}]),
                   encoding="utf-8")
    again = project_chat(repo, nexus_data, tmp_path)
    try:
        assert [g["id"] for g in again.groups()] == ["main", a, b]  # 格式不对的条目、和 main 重复的条目都忽略
        assert [m["text"] for m in again.get(a).store.all()] == ["甲的记录"]
        with pytest.raises(NexusError, match=f"群 {b} 打不开"):
            again.get(b)
        assert again.get().cfg.group == "main"
    finally:
        again.shutdown()


# ---------- 登记表 ----------

def test_registry_unreadable_or_malformed_is_empty_and_written_atomically(repo, nexus_data, tmp_path):
    chat = project_chat(repo, nexus_data, tmp_path)
    try:
        reg = registry(nexus_data, chat)
        assert chat.data.sessions(chat.key) == [] and not reg.exists()  # 还没有登记表；读的时候不建目录
        for bad in ("{坏的 json", '{"id": "x"}', '"x"', "[1, null, {\"id\": 3}]"):
            reg.parent.mkdir(exist_ok=True)
            reg.write_text(bad, encoding="utf-8")
            assert chat.data.sessions(chat.key) == [] and [g["id"] for g in chat.groups()] == ["main"], bad
        reg.unlink()
        reg.mkdir()  # 读不了（是个目录）
        assert chat.data.sessions(chat.key) == []
        reg.rmdir()
        sid = chat.create("话题")["id"]
        assert [g["id"] for g in json.loads(reg.read_text(encoding="utf-8"))] == [sid]
        assert sorted(p.name for p in reg.parent.iterdir()) == [reg.name]  # 临时文件已替换掉，没有残留
    finally:
        chat.shutdown()


# ---------- 删除 ----------

def test_delete_session_removes_log_summary_and_attachments(repo, dbp, tmp_path, nexus_data):
    with board(web.create_app(project_board(repo, dbp))) as c:
        chat = c.app.state.chat
        sid = c.post("/api/chat/groups", json={"name": "话题"}).json()["id"]
        other = c.post("/api/chat/groups", json={"name": "别的"}).json()["id"]
        for g in (sid, other, "main"):
            assert c.post("/api/chat/messages", params={"group": g}, json={"text": "图", "images": [b64(PNG)]}).status_code == 200
        log, att = repo / ".nexus" / "chat", chat.files["project"].root
        (log / f"{sid}.summary.json").write_text("{}", encoding="utf-8")
        assert (log / f"{sid}.jsonl").is_file() and (att / sid / "1").is_dir()
        for params in ({}, {"group": "main"}):
            res = c.delete("/api/chat/groups", params=params)
            assert res.status_code == 400 and "项目群不能删除" in res.json()["error"]
        for bad in BAD_GROUPS + ["UPPER", "a" * 41, "con"]:
            res = c.delete("/api/chat/groups", params={"group": bad})
            assert res.status_code == 400 and "不存在" in res.json()["error"], bad
        assert c.delete("/api/chat/groups", params={"group": sid}).json() == {"ok": True}
        assert not (log / f"{sid}.jsonl").exists() and not (log / f"{sid}.summary.json").exists() and not (att / sid).exists()
        assert sid not in chat.runners and c.get("/api/chat/state", params={"group": sid}).status_code == 400
        assert [g["id"] for g in json.loads(registry(nexus_data, chat).read_text(encoding="utf-8"))] == [other]
        for g in (other, "main"):  # 别的会话和项目群不受影响
            assert (log / f"{g}.jsonl").is_file() and len(list((att / g / "1").iterdir())) == 1
        again = c.post("/api/chat/groups", json={"name": "话题"}).json()["id"]  # 同名重建是一个新的空会话
        assert again == sid and c.get("/api/chat/state", params={"group": sid}).json()["messages"] == []


@pytest.mark.host  # 要建目录联接，沙箱里没有权限
def test_delete_refuses_paths_outside_roots_and_keeps_session_on_failure(repo, dbp, tmp_path, nexus_data, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep", encoding="utf-8")
    with board(web.create_app(project_board(repo, dbp))) as c:
        chat = c.app.state.chat
        sid = c.post("/api/chat/groups", json={"name": "话题"}).json()["id"]
        c.post("/api/chat/messages", params={"group": sid}, json={"text": "图", "images": [b64(PNG)]})
        att = chat.files["project"].root / sid
        att.rename(tmp_path / "moved")
        link_dir(att, outside)  # 附件目录被换成指向外面的链接：不在根目录内，整个拒绝
        res = c.delete("/api/chat/groups", params={"group": sid})
        assert res.status_code == 400 and "拒绝删除" in res.json()["error"]
        assert tree(outside) == ["keep.txt"] and (repo / ".nexus" / "chat" / f"{sid}.jsonl").is_file()
        assert sid in [g["id"] for g in c.get("/api/chat/state").json()["groups"]]
        (os.rmdir if os.name == "nt" else os.unlink)(att)  # 只去掉链接本身，换回原来的附件目录
        (tmp_path / "moved").rename(att)

        def fail(_):
            raise PermissionError("文件被占用（模拟）")

        with monkeypatch.context() as patch:
            patch.setattr(files_mod, "remove_tree", fail)
            res = c.delete("/api/chat/groups", params={"group": sid})
        assert res.status_code == 400 and "仍然保留" in res.json()["error"]
        assert [g["id"] for g in json.loads(registry(nexus_data, chat).read_text(encoding="utf-8"))] == [sid]  # 删除失败：仍然登记着
        assert c.delete("/api/chat/groups", params={"group": sid}).json() == {"ok": True}  # 可以重试
        assert json.loads(registry(nexus_data, chat).read_text(encoding="utf-8")) == [] and not att.exists()


# ---------- 新建项目、导入任务 ----------

def test_actions_work_in_sessions_and_stay_forbidden_in_general_groups(repo, dbp, monkeypatch, tmp_path, nexus_data, fake_init):
    with board(web.create_app(chat_board(repo, dbp, monkeypatch))) as c:  # 总入口：同时有项目会话和通用群
        chat = c.app.state.chat
        sid = c.post("/api/chat/groups", json={"name": "话题", "kind": "project"}).json()["id"]
        gid = c.post("/api/chat/groups", json={"name": "闲聊"}).json()["id"]
        session, general = chat.get(sid), chat.get(gid)
        dest = tmp_path / "work" / "demo"
        payload = json.dumps(dict(action="create_project", name="Demo", path=str(dest), template="default"))
        for run in (session, general):
            run.store.append("codex", PLAN)
            run.store.append("codex", payload)
        plan, card = 1, 2

        preview = c.get(f"/api/chat/messages/{plan}/plan", params={"group": sid})
        assert preview.status_code == 200 and len(preview.json()["tasks"]) == 3
        ids = c.post(f"/api/chat/messages/{plan}/import", params={"group": sid},
                     json={"confirmed": True, "token": preview.json()["token"]}).json()["ids"]
        assert list(ids) == ["T1", "T2", "T3"] and len(db.list_tasks(dbp, "", "all")) == 3
        proposal = next(m for m in c.get("/api/chat/state", params={"group": sid}).json()["messages"] if m["id"] == card)["proposal"]
        assert proposal and proposal["path"] == str(dest)
        write_root(nexus_data, tmp_path)
        res = c.post(f"/api/chat/messages/{card}/create_project", params={"group": sid}, json={"confirmed": True, "token": proposal["token"]})
        assert res.status_code == 200, res.text
        assert [a[0] for a in fake_init][:3] == ["init", "add", "commit"] and (dest / "AGENTS.md").is_file()
        assert str(dest) in [e.get("path") for e in projects.registry(nexus_data) if isinstance(e, dict)]

        token = actions.proposal(session, session.store.get(card))["token"]  # 通用群：同样的消息和凭据，一律拒绝
        assert actions.proposal(general, general.store.get(card)) is None
        for res in (c.get(f"/api/chat/messages/{plan}/plan", params={"group": gid}),
                    c.post(f"/api/chat/messages/{plan}/import", params={"group": gid}, json={"confirmed": True, "token": "x"}),
                    c.post(f"/api/chat/messages/{card}/create_project", params={"group": gid}, json={"confirmed": True, "token": token})):
            assert res.status_code == 400 and "只有项目群" in res.json()["error"]
        assert len(db.list_tasks(dbp, "", "all")) == 3
