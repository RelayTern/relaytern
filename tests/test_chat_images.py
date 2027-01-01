"""SPEC 第 12 节：群聊贴图（T-011）和 Nexus 数据目录（NEXUS_DATA_DIR）。三家 CLI 用 tests/fake_cli.py 模拟（test_chat.py 的 fake_clis）。
数据目录用 conftest 的 nexus_data：每个测试一个临时目录，在测试项目之外；测试从不读写真正的数据目录。"""

from __future__ import annotations

import base64
import dataclasses
import json
import os
import re
import shutil
import subprocess
import tomllib
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import pytest

from nexus import config as nx_config
from nexus import db as nx
from nexus import web
from nexus.chat import agents, config, files as files_mod, images, routes
from nexus.chat.store import HUMAN, SYSTEM
from nexus.db import NexusError

from .conftest import board, commit_all, git, init_repo
from .test_chat import (BAD_GROUPS, SPEC_COMMANDS, ai, fake_clis, fake_data, make, open_chat,  # noqa: F401（fake_clis、make 是 fixture）
                        settle, to_toml)

ROOT = Path(__file__).resolve().parents[1]  # 本项目：取真实的 .gitignore 和 chat.html
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
SAMPLES = {"png": PNG, "jpg": b"\xff\xd8\xff\xe0" + b"\0" * 16, "webp": b"RIFF\x10\0\0\0WEBPVP8 " + b"\0" * 8,
           "gif": b"GIF89a" + b"\0" * 10}
SVG = b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>'
BASE = "http://127.0.0.1:8765"
EXACT = PNG + b"\0" * (files_mod.MAX_BYTES - len(PNG))  # 正好 5 MB 的 PNG


def b64(data: bytes, prefix: str = "data:image/png;base64,") -> str:
    """页面发来的格式：data URL（前缀里声明的类型不采信）。"""
    return prefix + base64.b64encode(data).decode()


def link_dir(link: Path, target: Path) -> None:
    """建一个指向 target 的目录链接：Windows 用 junction（不需要管理员权限），其他系统用符号链接。"""
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


def tree(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*"))


def snapshot(*roots: Path) -> dict:
    """目录树里每个文件的内容和修改时间（目录只记存在）：前后对比，确认没有任何写入、新建或删除。"""
    return {str(p): (p.read_bytes(), p.stat().st_mtime_ns) if p.is_file() else "dir"
            for root in roots for p in sorted(root.rglob("*"))}


def chat_board(repo: Path, dbp: Path, monkeypatch, **chat) -> nx_config.Config:
    """repo 当作 Nexus 安装目录的看板（有通用群），端口 8765。"""
    (repo / ".nexus").mkdir(exist_ok=True)
    (repo / ".nexus" / "chat.toml").write_text(to_toml(fake_data(**{"max_consecutive_ai": 10, **chat})), encoding="utf-8")
    monkeypatch.setattr(routes, "HOME", repo)
    return nx_config.Config(project=repo, db=dbp, agent=None, stale_min=45, web_port=8765)


# ---------- 数据目录（NEXUS_DATA_DIR） ----------

def test_data_dir_must_not_overlap_install_or_any_attached_project(tmp_path):
    home, a, b = (tmp_path / n for n in ("Nexus", "projA", "projB"))
    for d in (home, a, b):
        d.mkdir()
    for root, what in ((home / "NexusData", "RelayTern 安装目录"), (home, "RelayTern 安装目录"), (tmp_path, "RelayTern 安装目录"),
                       (a / "runtime", "项目"), (a, "项目")):  # 在里面，或者反过来包含它：都拒绝
        with pytest.raises(NexusError, match=f"与{what} .*重叠.*NEXUS_DATA_DIR"):
            files_mod.Data(root, home, a)
    assert not (home / "NexusData").exists() and not (a / "runtime").exists()
    with pytest.raises(NexusError, match="不是绝对路径"):
        files_mod.Data("NexusData", home, a)
    data = tmp_path / "NexusData"
    for project in (a, b, a):  # 合格：登记本次的项目（重复启动不重复登记）
        files_mod.Data(data, home, project)
    assert json.loads((data / "projects.json").read_text(encoding="utf-8")) == [str(a.resolve()), str(b.resolve())]
    # 已接入的项目（用这个数据目录启动过看板的）同样算：数据目录挪进项目 A 之后，从项目 B 的看板启动也拒绝
    moved = a / "NexusData"
    shutil.copytree(data, moved)
    with pytest.raises(NexusError, match=f"与已接入的项目 {re.escape(str(a.resolve()))} 重叠"):
        files_mod.Data(moved, home, b)


def test_board_refuses_to_start_when_data_dir_inside_project(repo, dbp, monkeypatch, capsys):
    monkeypatch.setenv("NEXUS_DATA_DIR", str(repo / "NexusData"))
    with pytest.raises(SystemExit) as exc:
        web.main(["--project", str(repo), "--db", str(dbp)])
    err = capsys.readouterr().err
    assert exc.value.code == 2 and "RelayTern 看板启动失败" in err and "重叠" in err and "NEXUS_DATA_DIR" in err, err
    assert not (repo / "NexusData").exists() and not (repo / ".nexus").exists()


@pytest.mark.parametrize("value, expected", [(None, "apps/NexusData"), ("mine", "mine")])
def test_data_dir_defaults_next_to_install_and_env_overrides(repo, dbp, monkeypatch, tmp_path, value, expected):
    install = tmp_path / "apps" / "Nexus"
    install.mkdir(parents=True)
    monkeypatch.setattr(routes, "HOME", install)
    if value is None:
        monkeypatch.delenv("NEXUS_DATA_DIR")
    else:
        monkeypatch.setenv("NEXUS_DATA_DIR", str(tmp_path / value))
    app = web.create_app(nx_config.Config(project=repo, db=dbp, agent=None, stale_min=45, web_port=8765))
    try:
        assert app.state.chat.data.root == (tmp_path / expected).resolve()
    finally:
        app.state.chat.shutdown()


def test_old_general_groups_migrated_once_and_old_dir_kept(repo, dbp, monkeypatch, nexus_data, capsys):
    old = repo / "runtime" / "chat-general"
    (old / "news").mkdir(parents=True)
    (old / "news" / ".git").mkdir()
    groups = [{"id": "news", "name": "新闻", "kind": "general", "created_at": "2026-11-27T00:00:00+00:00"},
              {"id": "../evil", "name": "x", "kind": "general"}, {"id": "C:\\Windows", "name": "y", "kind": "general"}]
    (old / "groups.json").write_text(json.dumps(groups, ensure_ascii=False), encoding="utf-8")
    line = {"id": 1, "from": HUMAN, "mentions": [], "text": "旧消息", "timestamp": "2026-11-27T00:00:00+00:00", "reply_to": None}
    (old / "news" / "news.jsonl").write_text(json.dumps(line, ensure_ascii=False) + "\n", encoding="utf-8")
    (old / "news" / "news.summary.json").write_text(json.dumps({"upto": 0, "text": "旧摘要"}, ensure_ascii=False), encoding="utf-8")
    before = snapshot(old)
    cfg = chat_board(repo, dbp, monkeypatch)
    with board(web.create_app(cfg)) as c:
        err = capsys.readouterr().err
        assert "已把旧的通用群数据（1 个群）" in err and "旧目录保留没删" in err and "可以手动删除" in err, err
        state = c.get("/api/chat/state", params={"group": "news"}).json()
        assert [g["id"] for g in state["groups"]] == ["main", "news"] and state["messages"][0]["text"] == "旧消息"
        assert os.path.samefile(state["workdir"], nexus_data / "chat-general" / "news")
    new = nexus_data / "chat-general" / "news"
    assert sorted(p.name for p in new.iterdir()) == [".git", "news.jsonl", "news.summary.json"]  # .git 是新建的独立 git 根
    assert json.loads((nexus_data / "chat-groups.json").read_text(encoding="utf-8")) == groups[:1]
    assert snapshot(old) == before  # 旧目录原样保留，不删
    (old / "news" / "news.jsonl").write_text("", encoding="utf-8")  # 第二次启动不再迁移：旧目录的改动不会覆盖新位置
    with board(web.create_app(cfg)) as c:
        assert c.get("/api/chat/state", params={"group": "news"}).json()["messages"][0]["text"] == "旧消息"
    assert "迁移" not in capsys.readouterr().err


def test_get_endpoints_have_no_side_effects(repo, dbp, monkeypatch, nexus_data):
    """评审意见：所有 GET 接口不写配置、不建目录、不改状态（配置和每个群的工作线程都在启动时或 POST 里建好）。"""
    with board(web.create_app(chat_board(repo, dbp, monkeypatch))) as c:
        gid = c.post("/api/chat/groups", json={"name": "育儿"}).json()["id"]
        msgs = {g: c.post("/api/chat/messages", params={"group": g}, json={"text": "图", "images": [b64(PNG)]}).json()
                for g in ("main", gid)}
        key = c.post("/api/tasks", json={"title": "t", "spec": "s"}).json()["key"]
        chat = c.app.state.chat
        runners, before = dict(chat.runners), snapshot(repo, nexus_data)
        gets = ["/", "/chat", "/api/state", f"/api/tasks/{key}", "/api/chat/state", f"/api/chat/state?group={gid}&after=1",
                *(f"/api/chat/files/{m['id']}/{m['images'][0]}?group={g}" for g, m in msgs.items()),
                f"/api/chat/files/7/{'0' * 32}.png", f"/api/chat/files/7/{'0' * 32}.png?group={gid}"]
        gets += [f"/api/chat/{p}?group={quote(g, safe='')}" for g in BAD_GROUPS + ["new-group"] for p in ("state", "stream")]
        assert [c.get(u).status_code for u in gets][:8] == [200] * 8
        assert snapshot(repo, nexus_data) == before and chat.runners == runners


# ---------- 类型、数量和大小 ----------

def test_magic_bytes_decide_type_not_name_or_declared_type():
    assert [ext for _, ext in files_mod.decode([b64(d) for d in SAMPLES.values()], 10)] == list(SAMPLES)
    assert files_mod.decode([base64.b64encode(PNG).decode()], 10) == [(PNG, "png")]  # 不带 data: 前缀也行
    disguised = [SVG, b"\xef\xbb\xbf" + SVG, b"<?xml version='1.0'?>" + SVG, b"<html><script>alert(1)</script></html>",
                 b"%PDF-1.7", b"BM" + b"\0" * 20, b"\x89PNG", b"RIFF\0\0\0\0WAVEfmt ", b"GIF90a", b""]
    for data in disguised:  # 前缀都声称是 image/png，照样按内容拒绝
        with pytest.raises(NexusError, match="不是 PNG、JPEG、WEBP 或 GIF"):
            files_mod.decode([b64(data)], 10)
    for bad in ("不是base64!", "data:image/png;base64,@@@@"):
        with pytest.raises(NexusError, match="无法解码"):
            files_mod.decode([bad], 10)


def test_max_images_setting_default_and_range():
    assert tomllib.loads(config.DEFAULT.read_text(encoding="utf-8"))["chat"]["max_images"] == 8  # T-011 评审修复：默认 8
    assert config.parse(fake_data()).max_images == 8
    data = fake_data()
    data["chat"].pop("max_images")  # 旧的 chat.toml 没写这一项：同样默认 8
    assert config.parse(data).max_images == 8 and config.parse(data, "general").max_images == 8
    assert config.parse(fake_data(max_images=10)).max_images == 10  # 上限仍是 10
    assert config.parse(fake_data(max_images=1)).max_images == 1
    for bad in (0, 11, -1, "5", 2.5, True):
        with pytest.raises(NexusError, match=r"max_images=.* 无效.*1 到 10 之间的整数"):
            config.parse(fake_data(max_images=bad))


def test_size_and_count_limits():
    assert files_mod.decode([b64(EXACT)], 1)[0][1] == "png"
    with pytest.raises(NexusError, match="第 1 张图片 5.0 MB，超过 5 MB"):
        files_mod.decode([b64(EXACT + b"\0")], 10)
    with pytest.raises(NexusError, match="第 2 张图片超过 5 MB"):
        files_mod.decode([b64(PNG), "A" * (files_mod.MAX_BYTES * 2)], 10)  # 明显超限的不解码就拒绝
    with pytest.raises(NexusError, match="每条消息最多 10 张图片，这次有 11 张"):
        files_mod.decode([b64(PNG)] * 11, 10)
    with pytest.raises(NexusError, match="每条消息最多 3 张图片，这次有 4 张"):
        files_mod.decode([b64(PNG)] * 4, 3)
    assert len(files_mod.decode([b64(PNG)] * 10, 10)) == 10


def test_request_body_limit_follows_max_images(repo, dbp, monkeypatch):
    """请求体总上限 = 张数 × 5 MB（base64 后 ×4/3）+ 1 MB：张数取 chat.toml 的 max_images。"""
    def scope(size: int) -> dict:
        return {"method": "POST", "headers": [(b"host", b"127.0.0.1:8765"), (b"origin", BASE.encode()),
                                             (b"content-length", str(size).encode())]}

    guard = routes.Guard(None, 8765, SimpleNamespace(max_images=10))
    limit = 10 * files_mod.MAX_BYTES * 4 // 3 + 1024 * 1024
    assert len(json.dumps({"text": "x" * 4000, "images": [b64(EXACT)] * 10})) < limit  # 10 张 5 MB 的图加文字放得下
    assert guard.problem(scope(limit)) is None and guard.problem(scope(limit + 1))[0] == 413
    with board(web.create_app(chat_board(repo, dbp, monkeypatch, max_images=1))) as c:
        assert c.post("/api/chat/messages", json={"text": "x" * 4000, "images": [b64(EXACT)]}).status_code == 200
        over = json.dumps({"text": "x" * (files_mod.MAX_BYTES * 4 // 3 + 1024 * 1024)}).encode()
        res = c.post("/api/chat/messages", content=over, headers={"Content-Type": "application/json"})
        assert res.status_code == 413 and "上限 7 MB）：每条消息最多 1 张图片，每张不超过 5 MB" in res.json()["error"]
        chunked = c.post("/api/chat/messages", content=iter([b'{"text": "hi"}']), headers={"Content-Type": "application/json"})
        assert chunked.status_code == 413 and len(c.get("/api/chat/state").json()["messages"]) == 1


def test_upload_rejections_over_http(repo, dbp, monkeypatch, nexus_data):
    with board(web.create_app(chat_board(repo, dbp, monkeypatch, max_images=2))) as c:
        assert c.get("/api/chat/state").json()["max_images"] == 2
        cases = [([b64(PNG)] * 3, "每条消息最多 2 张图片，这次有 3 张"), ([b64(PNG), b64(SVG)], "第 2 张不是 PNG"),
                 ([b64(PNG + b"\0" * files_mod.MAX_BYTES)], "超过 5 MB")]
        for images, why in cases:
            res = c.post("/api/chat/messages", json={"text": "@Claude 看图", "images": images})
            assert res.status_code == 400 and why in res.json()["error"], res.text
        assert c.get("/api/chat/state").json()["messages"] == []
    assert not (nexus_data / "chat-attachments").exists()


# ---------- 存储与读图 ----------

def test_images_stored_in_data_dir_and_served_with_nosniff(repo, dbp, monkeypatch, nexus_data, tmp_path):
    with board(web.create_app(chat_board(repo, dbp, monkeypatch))) as c:
        chat = c.app.state.chat
        msg = c.post("/api/chat/messages", json={"text": "看看这两张", "images": [b64(PNG), b64(SAMPLES["gif"], "")]}).json()
        names = msg["images"]
        assert [n.rsplit(".", 1)[1] for n in names] == ["png", "gif"] and all(files_mod.NAME.fullmatch(n) for n in names)
        proot = chat.files["project"].root  # <数据目录>/chat-attachments/<项目名>-<路径哈希>/<群>/<消息>/
        assert proot.parent == (nexus_data / "chat-attachments").resolve() and re.fullmatch(r"repo-[0-9a-f]{8}", proot.name)
        assert sorted(p.name for p in (proot / "main" / str(msg["id"])).iterdir()) == sorted(names)
        assert (proot / "main" / str(msg["id"]) / names[0]).read_bytes() == PNG
        res = c.get(f"/api/chat/files/{msg['id']}/{names[0]}")
        assert res.status_code == 200 and res.content == PNG
        assert res.headers["content-type"] == "image/png" and res.headers["x-content-type-options"] == "nosniff"
        assert res.headers["content-security-policy"] == "default-src 'none'"
        assert c.get(f"/api/chat/files/{msg['id']}/{names[1]}").headers["content-type"] == "image/gif"
        history = (repo / ".nexus" / "chat" / "main.jsonl").read_text(encoding="utf-8")
        assert base64.b64encode(PNG).decode()[:24] not in history and names[0] in history  # 只记文件名，不写图片内容
        run = chat.get()
        assert run._line(run.store.get(msg["id"])).endswith(f"看看这两张 [图片 #{msg['id']}-1] [图片 #{msg['id']}-2]")
        # 通用群的附件在 chat-attachments/general/<群 id>/ 下
        gid = c.post("/api/chat/groups", json={"name": "育儿"}).json()["id"]
        g = c.post(f"/api/chat/messages?group={gid}", json={"text": "图", "images": [b64(PNG)]}).json()
        assert (nexus_data / "chat-attachments" / "general" / gid / "1" / g["images"][0]).read_bytes() == PNG
        assert c.get(f"/api/chat/files/1/{g['images'][0]}?group={gid}").content == PNG
        assert c.get(f"/api/chat/files/1/{g['images'][0]}").status_code == 400  # 别的群里没有这张图
        # 附件目录和登记表不在任何成员的工作目录（项目根目录、通用群的工作目录）之内
        for workdir in (repo, nexus_data / "chat-general" / gid):
            assert not files_mod.within(chat.data.attachments, workdir) and not files_mod.within(chat.data.registry, workdir)
        other = tmp_path / "other"  # 另一个项目的看板（同一个数据目录）：它的 main 群附件放在另一个目录
        other.mkdir()
        second = routes.Chat(other, files_mod.Data(nexus_data, repo, other), home=repo)
        try:
            assert second.files["project"].root.parent == proot.parent and second.files["project"].root != proot
        finally:
            second.shutdown()
    assert not [p for p in repo.rglob("*") if p.suffix in (".png", ".gif")]  # 项目里没有任何图片文件


def test_read_endpoint_rejects_traversal_and_bad_names(repo, dbp, monkeypatch):
    with board(web.create_app(chat_board(repo, dbp, monkeypatch))) as c:
        msg = c.post("/api/chat/messages", json={"text": "图", "images": [b64(PNG)]}).json()
        mid, name = msg["id"], msg["images"][0]
        stem = name.split(".")[0]
        names = ["..", "../chat.toml", "..\\..\\..\\.nexus\\chat.toml", "..%2F..%2F.nexus%2Fchat.toml", f"..\\{name}",
                 f"{stem.upper()}.png", f"{stem}.PNG", f"{stem}.svg", f"{stem}.png.svg", f"{stem}.html", f"{stem[:-1]}.png",
                 f"{stem}0.png", f"{stem}.png ", f"{stem}.png.", f"{stem}.png::$DATA", "CON.png", "nul", "C:\\Windows\\win.ini",
                 "/etc/passwd", f"{stem}.jpeg"]
        for n in names:
            res = c.get(f"/api/chat/files/{mid}/{quote(n, safe='')}")
            assert res.status_code >= 400 and res.content != PNG, (n, res.status_code)  # .. 会被规范化到别的路由
        for m in ["..", "0", "-1", "١", f"{mid} ", f"{mid}.0", "%2e%2e", "main", "C:"]:
            res = c.get(f"/api/chat/files/{quote(m, safe='')}/{name}")
            assert res.status_code >= 400 and res.content != PNG, (m, res.status_code)
        for g in BAD_GROUPS:
            assert c.get(f"/api/chat/files/{mid}/{name}", params={"group": g}).status_code == 400
        assert c.get(f"/api/chat/files/{mid}/{name}").content == PNG  # 对照：正确的路径能读
        # 磁盘上的文件被换成了 SVG：按扩展名声明类型之外，内容也要对得上，否则拒绝
        (c.app.state.chat.files["project"].root / "main" / str(mid) / name).write_bytes(SVG)
        res = c.get(f"/api/chat/files/{mid}/{name}")
        assert res.status_code == 400 and "内容与类型不符" in res.json()["error"]


@pytest.mark.host  # 要建目录联接，沙箱里没有权限
def test_attachment_paths_stay_inside_fixed_root(tmp_path):
    """群 id、消息 id 先按格式校验再拼到固定根目录下；拼出来的目录 resolve 之后不在根目录内（例如被换成了链接）也拒绝。"""
    f = files_mod.Files(tmp_path / "data" / "chat-attachments", "general")
    for gid, mid in (("..", "1"), ("main", ".."), ("a/b", "1"), ("C:", "1"), ("con", "1"), ("main", "-1"), ("main", "١"), ("main", "")):
        with pytest.raises(NexusError, match="图片不存在"):
            f.dir(gid, mid)
    assert f.dir("main", 3) == f.root / "main" / "3"
    outside = tmp_path / "outside"
    outside.mkdir()
    f.root.mkdir(parents=True)
    link_dir(f.root / "main", outside)
    with pytest.raises(NexusError, match="图片不存在"):
        f.save("main", 1, [(PNG, "png")])
    with pytest.raises(NexusError, match="图片不存在"):
        f.read("main", "1", "0" * 32 + ".png")
    assert list(outside.iterdir()) == []


def test_cli_image_paths_have_their_own_validation(tmp_path):
    f = files_mod.Files(tmp_path / "data" / "chat-attachments", "general")
    good = tuple(f.save("main", 3, [(PNG, "png"), (PNG, "png")]))
    assert f.check(good) == good and all(p.read_bytes() == PNG for p in good)
    root = f.root
    (root / "main" / "3" / "evil.png").write_bytes(PNG)
    bad = [tmp_path / "x.png", root / "main" / "3" / "evil.png", root / "main" / "3" / ".." / "3" / good[0].name,
           root / "main" / good[0].name, root / "main" / "3" / "x" / good[0].name, Path(good[0].name),
           root / ".." / "3" / good[0].name, root.parent / "other" / "main" / "3" / good[0].name,
           root / "main" / "3" / f"{good[0].stem}.png --dangerously-bypass-approvals-and-sandbox"]
    for p in bad:
        with pytest.raises(NexusError, match="不是服务端生成的附件路径"):
            f.check((p,))
    spaced = files_mod.Files(tmp_path / "my data & co" / "chat-attachments", "general")  # cmd.exe 特殊字符：不保存，也就不交给 CLI
    with pytest.raises(NexusError, match="含有空格或特殊字符"):
        spaced.save("main", 1, [(PNG, "png")])
    assert not (tmp_path / "my data & co").exists()


def test_history_numeric_fields_validated_on_load(make, tmp_path):
    """评审意见：历史记录可能被改；rank 等数值字段在服务端校验为整数（页面另外只用 textContent 渲染）。"""
    hist = tmp_path / ".nexus" / "chat" / "main.jsonl"
    hist.parent.mkdir(parents=True)
    base = {"from": "claude", "mentions": [], "text": "hi", "timestamp": "2026-11-28T00:00:00+00:00", "reply_to": None}
    lines = [{**base, "id": 1, "rank": '<img src=x onerror="alert(1)">', "duration_ms": "1s",
              "usage": {"input_tokens": "<b>9</b>", "output_tokens": 5, "cost_usd": 0.5}},
             {**base, "id": "2"}, {**base, "id": True}, {**base, "id": -1}, {**base, "id": 2.0}, "x", [1],
             {**base, "id": 2, "rank": 2.5, "reply_to": "1", "duration_ms": -3}, {**base, "id": 3, "rank": 2, "usage": "x"},
             {**base, "id": 3, "text": "重复的 id"}]
    hist.write_text("\n".join(json.dumps(x) for x in lines) + "\n{坏行\n", encoding="utf-8")
    msgs = make().store.all()
    assert [m["id"] for m in msgs] == [1, 2, 3] and msgs[2]["text"] == "hi"
    assert msgs[0]["rank"] is None and msgs[0]["duration_ms"] is None
    assert msgs[0]["usage"] == {"output_tokens": 5, "cost_usd": 0.5}
    assert msgs[1]["rank"] is None and msgs[1]["reply_to"] is None and msgs[1]["duration_ms"] is None
    assert msgs[2]["rank"] == 2 and msgs[2]["usage"] == {}


# ---------- 数值校验（T-011 评审修复：config.number 统一校验） ----------

def test_number_validator():
    top = config.MAX_INT
    assert top == 2**53 - 1 == 9007199254740991
    assert [config.number(v) for v in (0, 1, top)] == [0, 1, top]
    for bad in (top + 1, -1, True, False, 1.0, 2.5, "5", None, [1], float("nan")):  # bool、浮点、字符串都不算
        assert config.number(bad) is None, bad
    assert [config.number(v, text=True) for v in ("0", "42", str(top), 7)] == [0, 42, top, 7]  # URL 里的纯数字
    for bad in (str(top + 1), "-1", "+1", "1.5", "1e3", " 1", "", "\uff11", "\u0663", "9" * 5000):  # 全角、其他文字的数字不算
        assert config.number(bad, text=True) is None, bad
    assert [config.number(v, real=True) for v in (0, 0.5, 3, 1e300)] == [0, 0.5, 3, 1e300]
    for bad in (-0.01, -1, float("nan"), float("inf"), float("-inf"), True, "0.1", None):
        assert config.number(bad, real=True) is None, bad
    with pytest.raises(NexusError, match=r"续页游标 after 必须是 0 到 9007199254740991 之间的整数（收到的是 '-1'）"):
        config.number("-1", "续页游标 after", text=True)
    assert config.number(5, "x") == 5


def test_integer_params_must_be_safe_integers_else_400(repo, dbp, monkeypatch, nexus_data):
    top = config.MAX_INT
    with board(web.create_app(chat_board(repo, dbp, monkeypatch))) as c:
        first = c.post("/api/chat/messages", json={"text": "图", "images": [b64(PNG)]}).json()
        for after in ("-1", "abc", "1.5", "1e3", str(top + 1), "\uff11", "", "9" * 5000):  # 续页游标
            res = c.get("/api/chat/state", params={"after": after})
            assert res.status_code == 400 and "续页游标 after 必须是 0 到 9007199254740991 之间的整数" in res.json()["error"], after
        assert [m["id"] for m in c.get("/api/chat/state", params={"after": "0"}).json()["messages"]] == [1]
        assert c.get("/api/chat/state", params={"after": str(top)}).json()["messages"] == []
        for reply_to in ("1", 1.0, True, -1, top + 1, [1], {"id": 1}):  # JSON 里必须是整数
            res = c.post("/api/chat/messages", json={"text": "回复", "reply_to": reply_to})
            assert res.status_code == 400 and "要回复的消息编号 reply_to 必须是 0 到" in res.json()["error"], reply_to
        res = c.post("/api/chat/messages", json={"text": "回复", "reply_to": top})
        assert res.status_code == 400 and "#9007199254740991 不存在" in res.json()["error"]
        assert c.post("/api/chat/messages", json={"text": "回复", "reply_to": 1}).json()["reply_to"] == 1
        assert c.post("/api/chat/messages", json={"text": "不回复", "reply_to": None}).json()["reply_to"] is None
        assert len(c.get("/api/chat/state").json()["messages"]) == 3  # 被拒的请求都没有写入
        name = first["images"][0]
        assert c.get(f"/api/chat/files/1/{name}").status_code == 200
        for mid in (str(top + 1), "-1", "1.0", "\uff11"):  # 读图 URL 里的消息 id
            assert c.get(f"/api/chat/files/{quote(mid)}/{name}").status_code == 400, mid


def test_history_ids_and_usage_limited_to_safe_range(make, tmp_path):
    """历史记录：id 超过 2^53-1 的行跳过（页面用它做续页游标）；用量里不合格的值（小数、负数、超范围、NaN、Infinity）去掉。"""
    hist = tmp_path / ".nexus" / "chat" / "main.jsonl"
    hist.parent.mkdir(parents=True)
    base = {"from": "claude", "mentions": [], "text": "hi", "timestamp": "2026-11-28T00:00:00+00:00", "reply_to": None}
    top = config.MAX_INT
    lines = [{**base, "id": 1, "reply_to": 2**53, "rank": top + 1, "duration_ms": 2**60,
              "usage": {"input_tokens": 2.5, "output_tokens": -1, "cached_input_tokens": top + 1, "reasoning": True,
                        "cost_usd": float("nan")}},
             {**base, "id": 2, "usage": {"input_tokens": top, "output_tokens": 0, "cost_usd": float("inf")}},
             {**base, "id": 3, "usage": {"output_tokens": 7, "cost_usd": -0.5}},
             {**base, "id": 4, "usage": {"output_tokens": 7, "cost_usd": 1}},
             {**base, "id": top + 1, "text": "超范围的 id"}, {**base, "id": 2**64}, {**base, "id": top, "text": "最大的 id"}]
    hist.write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")  # NaN、Infinity 按 json 模块的写法写入
    assert "NaN" in hist.read_text(encoding="utf-8") and "Infinity" in hist.read_text(encoding="utf-8")
    msgs = make().store.all()
    assert [m["id"] for m in msgs] == [1, 2, 3, 4, top] and msgs[-1]["text"] == "最大的 id"
    assert (msgs[0]["reply_to"], msgs[0]["rank"], msgs[0]["duration_ms"], msgs[0]["usage"]) == (None, None, None, {})
    assert [m["usage"] for m in msgs[1:4]] == [{"input_tokens": top, "output_tokens": 0}, {"output_tokens": 7},
                                               {"output_tokens": 7, "cost_usd": 1}]


def test_cli_usage_validated_before_writing():
    """CLI 实时报告的用量逐项校验：Claude 的 output_tokens 必须是 0 到 2^53-1 的整数、cost_usd 必须是有限的非负数，
    不合格的记为空（None），不写入原值；Codex、agy 只留合格的整数。"""
    def claude(usage, cost) -> str:
        return json.dumps({"type": "result", "is_error": False, "result": "好", "total_cost_usd": cost, "usage": usage})

    good = {"input_tokens": 10, "cache_read_input_tokens": 5, "cache_creation_input_tokens": 1, "output_tokens": 3}
    assert agents.parse_output("claude", claude(good, 0.01)) == ("好", {"input_tokens": 16, "output_tokens": 3, "cost_usd": 0.01})
    assert agents.parse_output("claude", claude(good, 0))[1]["cost_usd"] == 0
    for bad in (-1, 2.5, "3", True, config.MAX_INT + 1, None, [3]):
        _, usage = agents.parse_output("claude", claude({**good, "output_tokens": bad}, 0.01))
        assert usage == {"input_tokens": 16, "output_tokens": None, "cost_usd": 0.01}, bad
        _, usage = agents.parse_output("claude", claude({**good, "cache_read_input_tokens": bad}, 0.01))
        assert usage["input_tokens"] is None and usage["output_tokens"] == 3, bad
    for bad in (-0.01, float("nan"), float("inf"), "0.01", True, None, {"usd": 1}):
        assert agents.parse_output("claude", claude(good, bad))[1]["cost_usd"] is None, bad
    assert agents.parse_output("claude", claude([1, 2], 0.01))[1] == {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.01}
    codex = "\n".join(json.dumps(e) for e in ({"type": "item.completed", "item": {"type": "agent_message", "text": "好"}},
                       {"type": "turn.completed", "usage": {"input_tokens": 20, "output_tokens": -4, "cached": 2.5, "r": True,
                                                            "big": 2**60}}))
    assert agents.parse_output("codex", codex) == ("好", {"input_tokens": 20})
    agy = json.dumps({"status": "SUCCESS", "response": "好", "usage": {"input_tokens": 30, "output_tokens": float("nan")}})
    assert agents.parse_output("agy", agy) == ("好", {"input_tokens": 30})


def test_bad_live_usage_is_written_as_null(make, tmp_path):
    """端到端：fake Claude 报告 NaN、负数和小数的用量，写进聊天记录的是 null，不是原值。"""
    run = make()
    run.post("@Claude 坏用量")
    reply = ai(settle(run))[0]
    assert reply["usage"] == {"input_tokens": None, "output_tokens": None, "cost_usd": None}
    line = (tmp_path / ".nexus" / "chat" / "main.jsonl").read_text(encoding="utf-8").splitlines()[-1]
    assert '"usage": {"input_tokens": null, "output_tokens": null, "cost_usd": null}' in line
    assert "NaN" not in line and "2.5" not in line


# ---------- 交给成员 ----------

def test_member_image_setting_defaults_and_validation(make):
    data = fake_data()
    assert {k: m["image"] for k, m in data["members"].items()} == {"claude": "path", "codex": "arg", "agy": "none"}
    for m in data["members"].values():
        m.pop("image")
    assert {k: m.image for k, m in config.parse(data).members.items()} == {"claude": "path", "codex": "arg", "agy": "none"}
    data["members"]["claude"]["image"] = "none"
    assert config.parse(data).members["claude"].image == "none"
    for key, bad in (("claude", "arg"), ("codex", "path"), ("agy", "arg"), ("agy", "path"), ("codex", "yes")):
        data = fake_data()
        data["members"][key]["image"] = bad
        with pytest.raises(NexusError, match=f"成员 {key} 的 image='{bad}' 无效"):
            config.parse(data)


def test_member_command_lines_with_images():
    default = tomllib.loads(config.DEFAULT.read_text(encoding="utf-8"))
    project, general = config.parse(default), config.parse(default, "general")
    imgs = tuple(Path("F:/NexusData/chat-attachments/cgm-0123abcd/main/5") / f"{c * 32}.png" for c in "ab")
    codex = agents.with_images(project.members["codex"], list(project.members["codex"].command), imgs)
    assert codex == SPEC_COMMANDS["codex"] + [f"--image={p}" for p in imgs]  # 官方图片参数放在最后
    claude = agents.with_images(project.members["claude"], list(project.members["claude"].command), imgs)
    assert claude == SPEC_COMMANDS["claude"] + [f"--add-dir={imgs[0].parent}"]  # 只加入这条消息的附件目录
    gclaude = agents.with_images(general.members["claude"], list(general.members["claude"].command), imgs)
    tools = gclaude.index("--tools")
    assert gclaude[tools:tools + 4] == ["--tools", "Read", "WebSearch", "WebFetch"] and gclaude[-1] == claude[-1]
    eq = dataclasses.replace(general.members["claude"], command=("claude", "-p", "--tools=WebSearch", "--strict-mcp-config"))
    assert agents.with_images(eq, list(eq.command), imgs)[:5] == ["claude", "-p", "--tools", "Read", "WebSearch"]
    agy = list(project.members["agy"].command)
    assert agents.with_images(project.members["agy"], list(agy), imgs) == agy  # 看不到图：命令不变
    assert agents.with_images(project.members["codex"], list(SPEC_COMMANDS["codex"]), ()) == SPEC_COMMANDS["codex"]
    for argv in (codex, claude, gclaude):  # 可能经 .cmd 启动：拼出的命令行没有 cmd.exe 特殊字符，也不需要加引号
        assert all(subprocess.list2cmdline([a]) == a and not set(a) & set('&|^%"<>()! \t\n') for a in argv), argv


def test_members_receive_images_in_parallel_and_relay(make, monkeypatch):
    seen: list[list[str]] = []
    inner = agents.Tree
    monkeypatch.setattr(agents, "Tree", lambda argv, cwd, stdin, chat=True, *env: (seen.append(list(argv)), inner(argv, cwd, stdin, chat, *env))[1])
    run = make(fake_data(max_consecutive_ai=10))
    for mode in ("parallel", "relay"):
        seen.clear()
        msg = run.post("@所有人 看图", mode=mode, images=files_mod.decode([b64(PNG), b64(PNG)], 10))
        assert msg["mode"] == mode and len(msg["images"]) == 2
        msgs = settle(run)
        replies = [m for m in ai(msgs) if m["reply_to"] == msg["id"]]
        texts = {m["from"]: m["text"] for m in replies}
        assert "[看到 2 张 ok=True add-dir=0 看不到=False]" in texts["codex"]
        assert "[看到 2 张 ok=True add-dir=1 看不到=False]" in texts["claude"]
        assert "[看到 0 张 ok=True add-dir=0 看不到=True]" in texts["agy"]
        notes = [m["text"] for m in msgs if m["from"] == SYSTEM and m["reply_to"] == msg["id"]]
        assert len(notes) == 1 and notes[0].startswith("Antigravity 看不到这张图（共 2 张）")
        paths = [str(p) for p in images.pick(run.store, run.files, run.cfg.group, msg["id"]).paths]
        assert len(paths) == 2
        argv = {a[0]: a for a in seen}
        assert argv["codex"][-2:] == [f"--image={p}" for p in paths]
        assert argv["claude"][-1] == f"--add-dir={Path(paths[0]).parent}"
        assert not [a for a in argv["agy"] if "--image" in a or "--add-dir" in a]
        if mode == "parallel":  # 并行：第几个完成；接力没有这个字段
            assert sorted(m["rank"] for m in replies) == [1, 2, 3]
        else:
            assert [m["from"] for m in replies] == ["claude", "codex", "agy"] and "rank" not in replies[0]
    later = run._prompt(run.cfg.members["codex"], msg["id"], {"upto": 0, "text": ""})
    assert f"看图 [图片 #{msg['id']}-1] [图片 #{msg['id']}-2]" in later and "base64" not in later and str(paths[0]) not in later.split("## 需要你回复的消息")[0]


def test_images_only_come_from_this_process_not_history(make, tmp_path, monkeypatch):
    """历史记录（.nexus/chat/*.jsonl）可能被改：交给 CLI 的路径由历史里的文件名重新拼出（T-029），但文件名必须是服务端生成的
    uuid.扩展名，并经 files.check 校验；不合格的只在提示词里写「已不存在」，不交给 CLI。"""
    seen: list[list[str]] = []
    inner = agents.Tree
    monkeypatch.setattr(agents, "Tree", lambda argv, cwd, stdin, chat=True, *env: (seen.append(list(argv)), inner(argv, cwd, stdin, chat, *env))[1])
    hist = tmp_path / ".nexus" / "chat" / "main.jsonl"
    hist.parent.mkdir(parents=True)
    forged = {"id": 1, "from": HUMAN, "mentions": ["codex"], "text": "@Codex 看图", "timestamp": "2026-11-28T00:00:00+00:00",
              "reply_to": None, "images": ["../../../../secret.png", "x.png --dangerously-bypass-approvals-and-sandbox"]}
    hist.write_text(json.dumps(forged) + "\n", encoding="utf-8")
    run = make()
    run._enqueue(["codex"], 1)
    texts = [m["text"] for m in ai(settle(run))]
    assert texts and "[看到 0 张" in texts[0]
    assert seen and not [a for a in seen[0] if "--image" in a or "secret" in a or "dangerously" in a]
    prompt = run._prompt(run.cfg.members["codex"], 1, {"upto": 0, "text": ""}, images.pick(run.store, run.files, "main", 1))
    assert "[图片 #1-1 已不存在]" in prompt and "[图片 #1-2 已不存在]" in prompt and "secret" not in prompt


def test_state_reports_member_image_ability_and_paths(repo, dbp, monkeypatch, nexus_data):
    with board(web.create_app(chat_board(repo, dbp, monkeypatch, max_images=4))) as c:
        state = c.get("/api/chat/state").json()
        assert {m["key"]: m["image"] for m in state["members"]} == {"claude": "path", "codex": "arg", "agy": "none"}
        assert state["project"] == repo.resolve().name and state["max_images"] == 4
        assert os.path.samefile(state["workdir"], repo)
        assert Path(state["attachments"]) == c.app.state.chat.files["project"].root / "main"


def test_pasting_images_leaves_git_status_clean_with_real_gitignore(tmp_path, monkeypatch, nexus_data):
    """评审意见：临时仓库用本项目真实的 .gitignore（数据库也放在默认的 runtime/nexus.db），贴图并让成员看图之后，
    git status --porcelain 为空（不排除任何路径）；附件只在数据目录里。"""
    repo = init_repo(tmp_path / "proj")
    shutil.copyfile(ROOT / ".gitignore", repo / ".gitignore")
    (repo / ".nexus").mkdir()
    (repo / ".nexus" / "chat.toml").write_text(to_toml(fake_data()), encoding="utf-8")
    commit_all(repo, "接入 nexus")
    dbp = repo / "runtime" / "nexus.db"
    nx.init_db(dbp)
    assert git(repo, "status", "--porcelain") == ""
    cfg = nx_config.Config(project=repo, db=dbp, agent=None, stale_min=45, web_port=8765)
    with board(web.create_app(cfg)) as c:
        msg = c.post("/api/chat/messages", json={"text": "@所有人 看图", "images": [b64(PNG), b64(SAMPLES["gif"])]}).json()
        run = c.app.state.chat.get()
        assert len(ai(settle(run))) == 3
        paths = images.pick(run.store, run.files, run.cfg.group, msg["id"]).paths
    assert len(paths) == 2 and all(p.is_file() and files_mod.within(p, nexus_data) for p in paths)
    assert git(repo, "status", "--porcelain") == ""
    assert not [p for p in repo.rglob("*") if p.suffix in (".png", ".gif")]


# ---------- 删除群 ----------

@pytest.mark.host  # 要建目录联接，沙箱里没有权限
def test_delete_general_group_removes_only_its_dirs(repo, dbp, monkeypatch, tmp_path, nexus_data):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep", encoding="utf-8")
    with board(web.create_app(chat_board(repo, dbp, monkeypatch))) as c:
        chat = c.app.state.chat
        gid = c.post("/api/chat/groups", json={"name": "育儿"}).json()["id"]
        other = c.post("/api/chat/groups", json={"name": "英语"}).json()["id"]
        for g in (gid, other, "main"):
            assert c.post("/api/chat/messages", params={"group": g}, json={"text": "图", "images": [b64(PNG)]}).status_code == 200
        gdir, adir = nexus_data / "chat-general" / gid, chat.files["general"].root / gid
        link_dir(gdir / "link", outside)  # 群工作目录（成员可写）里有指向外面的链接：只删链接本身，不跟进去
        (gdir / "readonly.txt").write_text("x", encoding="utf-8")
        os.chmod(gdir / "readonly.txt", 0o444)
        res = c.delete("/api/chat/groups", params={"group": gid}, headers={"Origin": "http://evil.example"})
        assert res.status_code == 403 and gdir.is_dir() and adir.is_dir()
        for params in ({}, {"group": "main"}):
            res = c.delete("/api/chat/groups", params=params)
            assert res.status_code == 400 and "项目群不能删除" in res.json()["error"]
        assert c.delete("/api/chat/groups", params={"group": gid}).json() == {"ok": True}
        assert not gdir.exists() and not adir.exists() and (outside / "keep.txt").read_text(encoding="utf-8") == "keep"
        assert [g["id"] for g in c.get("/api/chat/state").json()["groups"]] == ["main", other]
        assert c.get("/api/chat/state", params={"group": gid}).status_code == 400
        for root, g in ((chat.files["general"].root, other), (chat.files["project"].root, "main")):  # 别的群不受影响
            assert len(list((root / g / "1").iterdir())) == 1
        again = c.post("/api/chat/groups", json={"name": "育儿"}).json()["id"]  # 同名重建是一个新的空群
        assert again == gid and c.get("/api/chat/state", params={"group": gid}).json()["messages"] == []


@pytest.mark.host  # 要建目录联接，沙箱里没有权限
def test_delete_takes_group_id_only_from_url_and_checks_both_roots(repo, dbp, monkeypatch, tmp_path, nexus_data):
    """评审意见：删除群时群 id 只来自 URL，按 [a-z0-9-]{1,40} 校验后拼到固定根目录下，不用登记表里存的东西：
    登记表里伪造的条目（绝对路径、..、大写、保留名称）读的时候就被忽略；两个目录有一个不在各自根目录内就整个拒绝。"""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep", encoding="utf-8")
    with board(web.create_app(chat_board(repo, dbp, monkeypatch))) as c:
        chat = c.app.state.chat
        gid = c.post("/api/chat/groups", json={"name": "育儿"}).json()["id"]
        c.post("/api/chat/messages", params={"group": gid}, json={"text": "图", "images": [b64(PNG)]})
        forged = [str(outside), "../outside", "..", "UPPER", "a" * 41, "con", "x y"]
        reg = nexus_data / "chat-groups.json"
        entries = json.loads(reg.read_text(encoding="utf-8"))
        reg.write_text(json.dumps(entries + [{"id": f, "name": f, "kind": "general"} for f in forged]), encoding="utf-8")
        assert [g["id"] for g in c.get("/api/chat/state").json()["groups"]] == ["main", gid]
        for f in forged + BAD_GROUPS:
            res = c.delete("/api/chat/groups", params={"group": f})
            assert res.status_code == 400 and "不存在" in res.json()["error"], (f, res.text)
        work = nexus_data / "chat-general" / gid  # 工作目录被换成指向外面的链接：resolve 后不在根目录内，两个目录都不删
        work.rename(tmp_path / "moved")
        link_dir(work, outside)
        res = c.delete("/api/chat/groups", params={"group": gid})
        assert res.status_code == 400 and "拒绝删除" in res.json()["error"]
        assert tree(outside) == ["keep.txt"] and (chat.files["general"].root / gid / "1").is_dir()
        assert gid in [g["id"] for g in c.get("/api/chat/state").json()["groups"]]


# ---------- Host / Origin ----------

def test_host_and_origin_checked_for_the_whole_board(repo, dbp, monkeypatch):
    cfg = chat_board(repo, dbp, monkeypatch)
    writes = [("post", "/api/chat/messages", {"json": {"text": "@Claude 你好"}}), ("post", "/api/chat/groups", {"json": {"name": "x"}}),
              ("post", "/api/chat/pause", {}), ("post", "/api/chat/stop", {}), ("delete", "/api/chat/groups", {"params": {"group": "main"}}),
              ("post", "/api/tasks", {"json": {"title": "t", "spec": "s"}}), ("post", "/api/tasks/1/block", {}),
              ("post", "/api/agents/claude", {"json": {"memo": "x"}})]
    with board(web.create_app(cfg)) as c:
        origins = ["", "null", "http://evil.example", "http://127.0.0.1:9999", "https://127.0.0.1:8765", "http://127.0.0.1",
                   "http://127.0.0.1:8765.evil.example", "http://localhost.evil.example:8765", "http://[::1]:8765"]
        for origin in origins:
            for method, path, kw in writes:
                res = getattr(c, method)(path, headers={"Origin": origin}, **kw)
                assert res.status_code == 403 and "Origin" in res.json()["error"], (origin, path, res.text)
        for host in ("evil.example:8765", "127.0.0.1:9999", "127.0.0.1", "localhost", "127.0.0.2:8765", "[::1]:8765"):
            for method, path in (("get", "/api/state"), ("get", "/api/chat/state"), ("get", "/chat"), ("post", "/api/tasks")):
                res = c.request(method, path, headers={"Host": host})
                assert res.status_code == 403 and "Host" in res.json()["error"], (host, path)
        assert c.get("/api/state").json()["tasks"] == [] and c.get("/api/chat/state").json()["messages"] == []
        local = {"Host": "localhost:8765", "Origin": "http://localhost:8765"}  # localhost 加本端口同样可以
        assert c.post("/api/tasks", json={"title": "t", "spec": "s"}, headers=local).status_code == 200
    with board(web.create_app(cfg)) as c:  # 没有 Origin 的客户端（例如命令行）只能读，不能改
        c.headers.pop("Origin")
        assert c.get("/api/state").status_code == 200
        res = c.post("/api/tasks", json={"title": "t2", "spec": "s"})
        assert res.status_code == 403 and len(c.get("/api/state").json()["tasks"]) == 1


# ---------- 页面（chat.html） ----------

PAGE = (ROOT / "nexus" / "static" / "chat.html").read_text(encoding="utf-8")
SCRIPT = PAGE[PAGE.index("<script>"):PAGE.index("</script>")]


def js_function(name: str) -> str:
    """从页面脚本里取出一个顶层函数的源码（按花括号配对）。"""
    start = SCRIPT.index(f"function {name}(")
    start -= 6 if SCRIPT[start - 6:start] == "async " else 0
    depth, i = 0, SCRIPT.index("{", SCRIPT.index(")", start))
    while True:
        depth += {"{": 1, "}": -1}.get(SCRIPT[i], 0)
        if depth == 0:
            return SCRIPT[start:i + 1]
        i += 1


TR = "let EN = null;\n" + js_function("trKey") + "\n" + js_function("tr") + "\nconst trMsg = (text) => text;\n"  # 单独运行页面里的函数时要带上的：中文界面的 tr（T-151）


def test_page_renders_dynamic_data_as_text_only():
    """评审意见：页面里所有动态数据都用 textContent / 文本节点渲染，不用 innerHTML 拼接（rank 也不例外）。"""
    code = re.sub(r"^\s*//.*$|  // .*$", "", SCRIPT, flags=re.M)
    assert not re.search(r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|\beval\(|new Function|setAttribute\(\"on", code)
    assert "Number.isInteger(m.rank)" in code and "textContent" in code


def test_page_paste_and_drop_use_the_same_checks():
    paste = SCRIPT[SCRIPT.index('addEventListener("paste"'):]
    drop = SCRIPT[SCRIPT.index('composer.addEventListener("drop"'):]
    assert paste.index("addFiles(list)") < paste.index("});") and drop.index("addFiles([...e.dataTransfer.files])") < drop.index("});")
    assert "file.type" not in SCRIPT and "IMAGE_TYPES" not in SCRIPT  # 不看浏览器给的类型，也不看扩展名
    assert "const MAX_IMAGES" not in SCRIPT and "S.max_images" in SCRIPT  # 张数上限来自服务端（chat.toml 的 max_images）


NODE = shutil.which("node")
HARNESS = r"""
const MAX_BYTES = 5 * 1024 * 1024;
let images = [], shown = [], max = 3;
const maxImages = () => max, renderPending = () => {}, showError = (m) => shown.push(m);
class FileReader {  // node 没有 FileReader：按 Blob 的类型拼 data URL
  readAsDataURL(blob) { blob.arrayBuffer().then((b) => { this.result = `data:${blob.type};base64,` + Buffer.from(b).toString("base64"); this.onload(); }); }
}
const png = Uint8Array.from(Buffer.from(process.argv[2], "base64")), enc = (s) => new TextEncoder().encode(s);
(async () => {
  const out = { sniff: [png, enc('<svg onload="alert(1)">'), Uint8Array.from([0xff, 0xd8, 0xff, 0xe0]), enc("GIF89a...."),
                        enc("RIFF\0\0\0\0WEBPVP8 "), enc("GIF90a"), new Uint8Array(0)].map(sniff) };
  await addFiles([new File([enc("<svg/>")], "cat.png", { type: "image/png" }), new File([png], "photo.txt", { type: "text/plain" }),
                  new File([enc("<html>")], "a.gif", { type: "image/gif" })]);
  out.first = { count: images.length, data: images.map((i) => i.data.split(",")[0]), error: shown.at(-1) };
  await addFiles([1, 2, 3, 4].map((n) => new File([png], `${n}.png`)));
  out.second = { count: images.length, error: shown.at(-1) };
  images = [];
  await addFiles([new File([new Uint8Array(MAX_BYTES + 1)], "big.png", { type: "image/png" }), new File([png], "ok.bin")]);
  out.third = { count: images.length, error: shown.at(-1) };
  console.log(JSON.stringify(out));
})();
"""


@pytest.mark.skipif(NODE is None, reason="需要 node 才能直接运行页面脚本里的函数")
def test_page_image_checks_by_magic_bytes_and_count_limit(tmp_path):
    """直接运行页面里的 sniff / readImage / addFiles（粘贴和拖入共用）：只按魔数判断（伪装成 .png 的 SVG、声称 image/gif 的 HTML
    都拒绝，扩展名是 .txt 的真 PNG 照收，类型按魔数改成 image/png）；超过张数时提示「一次最多 N 张」，多出的不加入。"""
    script = tmp_path / "page.js"
    script.write_text(TR + "\n".join(js_function(n) for n in ("kb", "sniff", "readImage", "addFiles")) + HARNESS, encoding="utf-8")
    out = subprocess.run([NODE, str(script), base64.b64encode(PNG).decode()], capture_output=True, timeout=60)
    assert out.returncode == 0, out.stderr.decode("utf-8", "replace")
    res = json.loads(out.stdout)
    assert res["sniff"] == ["image/png", None, "image/jpeg", "image/gif", "image/webp", None, None]
    assert res["first"]["count"] == 1 and res["first"]["data"] == ["data:image/png;base64"]
    assert "「cat.png」不是 PNG、JPEG、WEBP 或 GIF 图片" in res["first"]["error"] and "「a.gif」不是" in res["first"]["error"]
    assert res["second"] == {"count": 3, "error": "一次最多 3 张，多出的 2 张没有加入。"}
    assert res["third"]["count"] == 1 and "「big.png」 5.0 MB，超过 5 MB 的上限" in res["third"]["error"]


# ---------- 删除通用群的页面入口（T-018） ----------

def test_page_delete_uses_in_page_dialog_not_browser_confirm():
    """删除群不用浏览器自带的 alert / confirm：页面里有自己的确认框，写明「永久删除，无法恢复」；DELETE 请求只在「确认删除」里发。"""
    code = re.sub(r"^\s*//.*$|  // .*$", "", SCRIPT, flags=re.M)
    assert not re.search(r"\b(confirm|alert)\(", code)
    assert code.count('"DELETE"') == 1 and '"DELETE"' in js_function("confirmDelete")
    dialog = PAGE[PAGE.index('<dialog id="del-dialog"'):PAGE.index("</dialog>")]
    assert "聊天记录和图片将被永久删除，无法恢复" in dialog and '<b id="del-name"></b>' in dialog
    assert ">取消</button>" in dialog and ">确认删除</button>" in dialog


DELETE_PAGE_FUNCTIONS = ("el", "baseOf", "local", "q", "writeLimit", "api", "isSession", "denied", "requestSay", "groupItem", "renderGroups", "showDelError", "askDelete", "sayDelete", "cancelDelete", "afterDelete",
                         "confirmDelete")
DELETE_HARNESS = r"""
// 假 DOM：只实现上面这些函数用到的部分；fetch 只记下请求（之后由 Python 原样发给真实看板）
const ids = {}, calls = [], info = [], embedded = false;
let focused = null, gate = null, failNext = null, refreshed = 0;
class FakeEl {
  constructor(tag) { Object.assign(this, { tag, children: [], style: {}, className: "", textContent: "", open: false, disabled: false }); }
  append(...k) { this.children.push(...k); }
  replaceChildren(...k) { this.children = k; }
  showModal() { if (this.open) throw new Error("showModal on an open dialog"); this.open = true; }
  close() { this.open = false; }
  focus() { focused = this.id; }
}
const document = { createElement: (tag) => new FakeEl(tag) };
const $ = (id) => ids[id] || (ids[id] = Object.assign(new FakeEl("div"), { id }));
const location = { port: "8765", href: "" };
const fetch = async (url, opts) => {
  calls.push({ url, method: (opts && opts.method) || "GET" });
  if (gate) await gate;
  if (failNext) { const error = failNext; failNext = null; return { ok: false, status: 400, json: async () => ({ error }) }; }
  return { ok: true, status: 200, json: async () => ({ ok: true }) };
};
const refresh = () => { refreshed++; }, showInfo = (m) => info.push(m);
const [groups, GROUP, other, project] = JSON.parse(process.argv[2]);
let S = { group: GROUP, project, groups }, groupsKey = "", deleting = null, busy = false;

const text = (n) => typeof n === "string" ? n : n.textContent + n.children.map(text).join("");
const rows = (id) => $(id).children.map((r) => r.className === "sidebar-empty" ? { empty: text(r) } : {
  name: text(r.children[0].children[0].children[0]), active: r.children[0].className.includes("active"),
  del: r.children.some((k) => k.tag === "button") });
const delButton = (gid) => $("general-list").children.find((r) => r.children[0].href === `/chat?group=${gid}`).children[1];
const dialog = () => ({ open: $("del-dialog").open, name: $("del-name").textContent, error: $("del-error").textContent });

(async () => {
  const out = {};
  renderGroups();
  out.initial = { general: rows("general-list"), project: rows("project-list") };
  askDelete(groups.find((g) => g.kind === "project"));  // 项目群：打不开确认框
  out.project = { ...dialog(), calls: calls.length };
  delButton(other).onclick();  // 点别的通用群的「删除」：只弹确认框
  out.asked = { ...dialog(), focused, calls: calls.length };
  cancelDelete();
  await confirmDelete();  // 取消之后再点确认：什么都不发
  out.cancelled = { ...dialog(), deleting, calls: calls.length };
  delButton(other).onclick();
  failNext = "删除群的目录失败（模拟），群仍然保留，请稍后重试。";
  await confirmDelete();
  out.failed = { ...dialog(), calls: calls.splice(0), general: rows("general-list").length, disabled: $("del-ok").disabled,
                 label: $("del-ok").textContent };
  cancelDelete();
  delButton(other).onclick();
  let release;
  gate = new Promise((r) => (release = r));
  const pending = confirmDelete();
  cancelDelete();  // 请求进行中：取消和再点确认都不起作用
  await Promise.race([confirmDelete(), new Promise((r) => setTimeout(r, 50))]);
  out.busy = { ...dialog(), disabled: $("del-ok").disabled, label: $("del-ok").textContent, calls: calls.length };
  gate = null;
  release();
  await pending;
  out.other = { ...dialog(), calls: calls.splice(0), general: rows("general-list"), href: location.href, refreshed, info: info.at(-1) };
  delButton(GROUP).onclick();  // 删当前打开的群：跳走
  await confirmDelete();
  out.current = { ...dialog(), calls: calls.splice(0), href: location.href };
  const g = (id, kind = "general") => ({ id, kind });
  const three = [g("main", "project"), g("x"), g("y"), g("z")];
  out.next = [afterDelete(three, "x"), afterDelete(three, "y"), afterDelete(three, "z"), afterDelete(three.slice(0, 2), "x")];
  console.log(JSON.stringify(out));
})();
"""


@pytest.mark.skipif(NODE is None, reason="需要 node 才能直接运行页面脚本里的函数")
def test_page_delete_group_needs_confirm_then_server_deletes(repo, dbp, monkeypatch, tmp_path, nexus_data):
    """直接运行页面里删除群的函数（假 DOM，fetch 只记下请求），再把页面发出的请求原样发给真实看板：
    项目群没有删除入口、也打不开确认框；点「删除」只弹确认框，取消（之后再点确认也一样）什么请求都不发，看板上的群和目录都在；
    接口报错时确认框不关、显示原因；请求进行中不能取消也不会重复发；确认后只发一次 DELETE /api/chat/groups?group=<被删的群>
    （不是当前群的 id），删别的群时左栏就地刷新，删当前群时跳到下一个群；看板收到后删掉聊天记录和附件目录，仍然拒绝删除项目群。"""
    with board(web.create_app(chat_board(repo, dbp, monkeypatch))) as c:
        chat = c.app.state.chat
        a = c.post("/api/chat/groups", json={"name": "育儿"}).json()["id"]
        b = c.post("/api/chat/groups", json={"name": "英语"}).json()["id"]
        for g in (a, b, "main"):
            assert c.post("/api/chat/messages", params={"group": g}, json={"text": "图", "images": [b64(PNG)]}).status_code == 200
        dirs = [d for g in (a, b) for d in (nexus_data / "chat-general" / g, chat.files["general"].root / g)]
        assert all(d.is_dir() for d in dirs) and (nexus_data / "chat-general" / a / f"{a}.jsonl").is_file()
        state = c.get("/api/chat/state", params={"group": a}).json()
        script = tmp_path / "page.js"
        script.write_text(TR + "\n".join(js_function(n) for n in DELETE_PAGE_FUNCTIONS) + DELETE_HARNESS, encoding="utf-8")
        out = subprocess.run([NODE, str(script), json.dumps([state["groups"], a, b, state["project"]])], capture_output=True, timeout=60)
        assert out.returncode == 0, out.stderr.decode("utf-8", "replace")
        res = json.loads(out.stdout)

        assert res["initial"] == {"general": [{"name": "育儿", "active": True, "del": True}, {"name": "英语", "active": False, "del": True}],
                                  "project": [{"name": "repo", "active": False, "del": False}]}
        assert res["project"] == {"open": False, "name": "", "error": "", "calls": 0}
        assert res["asked"] == {"open": True, "name": "英语", "error": "", "focused": "del-cancel", "calls": 0}
        assert res["cancelled"] == {"open": False, "name": "英语", "error": "", "deleting": None, "calls": 0}
        assert [g["id"] for g in c.get("/api/chat/state").json()["groups"]] == ["main", a, b]  # 取消：看板上什么都没删
        assert all(d.is_dir() for d in dirs)

        delete_b = [{"url": f"/api/chat/groups?group={b}", "method": "DELETE"}]
        assert res["failed"] == {"open": True, "name": "英语", "error": "删除群的目录失败（模拟），群仍然保留，请稍后重试。",
                                 "calls": delete_b, "general": 2, "disabled": False, "label": "确认删除"}
        assert res["busy"] == {"open": True, "name": "英语", "error": "", "disabled": True, "label": "删除中…", "calls": 1}
        assert res["other"] == {"open": False, "name": "英语", "error": "", "calls": delete_b, "href": "",
                                "general": [{"name": "育儿", "active": True, "del": True}], "refreshed": 1, "info": "已删除通用群「英语」。"}
        assert res["current"] == {"open": False, "name": "育儿", "error": "", "href": "/chat",
                                  "calls": [{"url": f"/api/chat/groups?group={a}", "method": "DELETE"}]}
        assert res["next"] == ["/chat?group=y", "/chat?group=z", "/chat?group=y", "/chat"]

        for call in res["other"]["calls"] + res["current"]["calls"]:  # 页面发出的请求，带本看板的 Origin 原样发给看板
            r = c.request(call["method"], call["url"])
            assert r.status_code == 200 and r.json() == {"ok": True}, r.text
        assert [g["id"] for g in c.get("/api/chat/state").json()["groups"]] == ["main"]
        assert not any(d.exists() for d in dirs) and not set(chat.runners) & {a, b}
        assert len(list((chat.files["project"].root / "main" / "1").iterdir())) == 1  # 项目群的图片不受影响
        for params in ({}, {"group": "main"}):  # 页面不给项目群删除入口，接口也拒绝
            r = c.delete("/api/chat/groups", params=params)
            assert r.status_code == 400 and "项目群不能删除" in r.json()["error"]
        assert c.get("/api/chat/state").status_code == 200
