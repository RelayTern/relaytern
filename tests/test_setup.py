"""在看板上接入已有项目、修改允许的工作根目录（T-146，nexus/setup.py）。子看板用 tests/fake_board.py 代替。"""

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from nexus import commit, config, db as nx, projects, reply, setup, web
from nexus.chat.files import remove_tree
from nexus.db import NexusError
from nexus.tools import attach
from tests.conftest import board, commit_all, empty_repo, git, init_repo
from tests.test_auth import app  # noqa: F401  fixture：总入口
from tests.test_hub import fake, register, wait_status
from tests.test_keys import bearer, events, make_key
from tests.test_project_actions import write_root
from tests.test_push import isolated_env  # noqa: F401  不受本机 git 配置影响

BAT = "start-nexus.bat"


@pytest.fixture
def client(app, monkeypatch):  # noqa: F811
    app.state.hub.command = fake
    yield board(app)
    app.state.hub.close()


@pytest.fixture
def shop(tmp_path) -> Path:
    """要接入的旧项目：有自己的 AGENTS.md，和一个还没提交的改动、一个没跟踪的文件。"""
    path = init_repo(tmp_path / "work" / "shop")
    (path / "AGENTS.md").write_text("# 我的规矩\n", encoding="utf-8")
    commit_all(path, "init shop")
    (path / "app.py").write_text("改到一半\n", encoding="utf-8")
    (path / "notes.txt").write_text("随手记\n", encoding="utf-8")
    return path


def snapshot(root: Path) -> dict:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def preview(client, path, name="", code=200) -> dict:
    r = client.post("/api/hub/attach/preview", json={"path": str(path), "name": name})
    assert r.status_code == code, r.text
    return r.json()


def confirm(client, path, seen, commit=True, name="", code=200) -> dict:
    r = client.post("/api/hub/attach", json={"path": str(path), "name": name, "commit": commit, "token": seen["token"]})
    assert r.status_code == code, r.text
    return r.json()


def committed(path) -> set[str]:
    return set(git(path, "show", "--name-only", "--format=", "HEAD").split())


def status(path) -> set[str]:  # 假看板自己写的文件不算
    lines = git(path, "status", "--porcelain", "--untracked-files=all").splitlines()
    return {line for line in lines if line[3:] not in ("starts", "pid")}


# ---------- 预览 ----------


def test_preview_lists_every_file_and_writes_nothing(client, shop, nexus_data):
    before, table = snapshot(shop), nexus_data / "projects.json"
    listed = table.read_bytes() if table.exists() else None
    seen = preview(client, f'"{shop}"')  # 资源管理器复制的地址带引号
    assert snapshot(shop) == before and (table.read_bytes() if table.exists() else None) == listed
    files = {f["path"]: f for f in seen["files"]}
    assert (seen["name"], seen["path"], seen["commit_problem"]) == ("shop", str(shop), "")
    assert files[".mcp.json"]["status"] == files[BAT]["status"] == files[".nexus/auto/first.md"]["status"] == "新建"
    assert files["AGENTS.md"]["status"] == files[".gitignore"]["status"] == "合并"
    assert "+.nexus/chat/" in files[".gitignore"]["lines"] and not any("我的规矩" in line for line in files["AGENTS.md"]["lines"])
    assert files[".mcp.json"]["lines"] == [] and not any(f["ignored"] for f in files.values())
    assert preview(client, shop) == seen  # 再预览一次结果一样


def test_preview_marks_skipped_and_replaced(client, shop):
    (shop / ".nexus" / "auto").mkdir(parents=True)
    (shop / ".nexus" / "auto" / "first.md").write_text("自己写的\n", encoding="utf-8")
    (shop / ".mcp.json").write_text('{"mcpServers": {"mine": {"command": "x"}}}', encoding="utf-8")
    files = {f["path"]: f for f in preview(client, shop)["files"]}
    assert files[".nexus/auto/first.md"] == {"path": ".nexus/auto/first.md", "status": "跳过", "lines": [], "ignored": False}
    lines = files[".mcp.json"]["lines"]
    assert lines[0] == '-{"mcpServers": {"mine": {"command": "x"}}}' and any('"nexus": {' in line for line in lines)  # 换掉的行也照实列出


def test_plan_matches_what_the_command_line_writes(client, shop, tmp_path, capsys):
    """看板写出来的文件和命令行一样。"""
    other = init_repo(tmp_path / "cli" / "shop")
    (other / "AGENTS.md").write_text("# 我的规矩\n", encoding="utf-8")
    attach.attach(other, attach.PORT)
    printed = [line.split(" ", 1) for line in capsys.readouterr().out.splitlines()[:-2]]
    seen = preview(client, shop)
    assert [[f["status"], f["path"]] for f in seen["files"]] == printed
    confirm(client, shop, seen)
    for _, rel in printed:
        text = (shop / rel).read_text(encoding="utf-8").replace(shop.as_posix(), other.as_posix())
        assert text == (other / rel).read_text(encoding="utf-8"), rel


@pytest.mark.parametrize("case, words", [
    ("relative", "完整绝对路径"), ("missing", "没有这个目录"), ("sub", "Git 仓库根目录"), ("plain", "Git 仓库根目录"), ("home", "重叠"), ("parent", "重叠"),
    ("data", "重叠"), ("conflict", "冲突"), ("listed", "已经接入过"), ("unlisted", "已经接入过"), ("duplicate", "已经被"), ("hub-name", "已经被"),
    ("no-name", "英文名")])
def test_preview_refuses_and_explains(client, shop, repo, tmp_path, nexus_data, case, words):
    path, name = shop, ""
    if case == "relative":
        path = "work/shop"
    elif case == "missing":
        path = tmp_path / "nowhere"
    elif case == "sub":
        (path := shop / "src").mkdir()
    elif case == "plain":
        (path := tmp_path / "plain").mkdir()
    elif case in ("home", "parent"):
        path = {"home": repo, "parent": repo.parent}[case]
    elif case == "data":
        path = empty_repo(nexus_data / "inside")
    elif case == "conflict":
        (shop / ".mcp.json").write_text('{"mcpServers": {"nexus": {"command": "别的"}}}', encoding="utf-8")
    elif case in ("listed", "unlisted"):
        attach.attach(shop, 8770)
        if case == "listed":
            register(nexus_data, shop)
    elif case == "duplicate":
        (tmp_path / "old" / "Shop").mkdir(parents=True)  # 大小写不同也算重复；还没接入的也算
        register(nexus_data, tmp_path / "old" / "Shop")
    elif case == "hub-name":
        name = repo.name
    elif case == "no-name":
        path = init_repo(tmp_path / "work" / "商店")
    before = snapshot(shop)
    assert words in preview(client, path, name, 400)["error"]
    assert words in confirm(client, path, {"token": "x"}, name=name, code=400)["error"]  # 跳过预览直接确认也一样
    assert snapshot(shop) == before


@pytest.mark.host
def test_preview_refuses_links(client, shop, tmp_path):
    link = tmp_path / "link"
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(tmp_path / "work"), str(link))
    else:
        link.symlink_to(tmp_path / "work", target_is_directory=True)
    error = preview(client, link / "shop", code=400)["error"]
    assert "链接" in error and str(shop) in error


def test_link_in_the_path_is_refused(client, shop, tmp_path, monkeypatch):
    """沙箱里建不了联接：让上一级目录看起来是联接。"""
    monkeypatch.setattr(Path, "is_junction", lambda self: self == shop.parent)
    assert "链接" in preview(client, shop, code=400)["error"]


def test_unreadable_registry_stops(client, shop, nexus_data):
    (nexus_data / "projects.json").write_text("{", encoding="utf-8")
    assert "登记表" in preview(client, shop, code=400)["error"]


# ---------- 预览以后变了 ----------


@pytest.mark.parametrize("change", ["merged", "created", "staged", "name"])
def test_confirm_stops_when_project_changed(client, shop, nexus_data, change):
    seen, name = preview(client, shop), ""
    if change == "merged":
        (shop / "AGENTS.md").write_text("# 又改了\n", encoding="utf-8")
    elif change == "created":
        (shop / "CLAUDE.md").write_text("新写的\n", encoding="utf-8")
    elif change == "staged":  # 能不能顺便提交变了，也要重新看
        git(shop, "add", "app.py")
    else:
        name = "store"
    before, head = snapshot(shop), git(shop, "rev-parse", "HEAD")
    assert "重新预览" in confirm(client, shop, seen, name=name, code=400)["error"]
    assert snapshot(shop) == before and git(shop, "rev-parse", "HEAD") == head
    assert not any(projects.path_of(i) == shop for i in projects.registry(nexus_data))
    assert confirm(client, shop, preview(client, shop, name), name=name)["name"] == (name or "shop")  # 重新预览以后可以


def test_other_changes_do_not_matter(client, shop):
    seen = preview(client, shop)
    (shop / "app.py").write_text("接着改\n", encoding="utf-8")  # 接入不碰的文件
    assert confirm(client, shop, seen)["commit"]


# ---------- 提交 ----------


def test_commit_contains_only_attached_files(client, shop):
    git(shop, "config", "user.name", "店主")
    before, seen = status(shop), preview(client, shop)
    done = confirm(client, shop, seen)
    assert done["commit"] == git(shop, "rev-parse", "HEAD").strip() and (done["uncommitted"], done["manual"], done["problem"]) == ("", [], "")
    assert committed(shop) == {f["path"] for f in seen["files"]}
    assert status(shop) == before == {" M app.py", "?? notes.txt"}  # 别的改动原样保留
    assert git(shop, "log", "-1", "--format=%an %s").strip() == f"店主 {setup.MESSAGE}"
    assert done["plugin"].startswith("agy plugin install ")


def test_without_the_box_nothing_is_committed(client, shop):
    head = git(shop, "rev-parse", "HEAD")
    done = confirm(client, shop, preview(client, shop), commit="true")  # 只认 JSON true
    assert not done["commit"] and "没有选" in done["uncommitted"] and git(shop, "rev-parse", "HEAD") == head
    assert (shop / ".mcp.json").is_file() and len(done["manual"]) == 2 and not git(shop, "diff", "--cached", "--name-only")


@pytest.mark.parametrize("case, words", [("staged", "暂存区"), ("merge", "正在合并"), ("rebase", "正在变基"), ("am", "正在变基"), ("pick", "cherry-pick"),
                                         ("detached", "分支"), ("dirty", "AGENTS.md"), ("untracked", "CLAUDE.md"), ("ignored", "都被 .gitignore 忽略")])
def test_not_committed_when_the_project_is_busy(client, shop, case, words):
    dot = shop / ".git"
    if case == "staged":
        git(shop, "add", "app.py")
    elif case in ("merge", "pick"):
        (dot / {"merge": "MERGE_HEAD", "pick": "CHERRY_PICK_HEAD"}[case]).write_text(git(shop, "rev-parse", "HEAD"), encoding="utf-8")
    elif case in ("rebase", "am"):
        (dot / {"rebase": "rebase-merge", "am": "rebase-apply"}[case]).mkdir()
    elif case == "detached":
        git(shop, "checkout", "-q", "--detach")
    elif case == "dirty":
        (shop / "AGENTS.md").write_text("# 我的规矩\n还没提交的一条\n", encoding="utf-8")
    elif case == "untracked":
        (shop / "CLAUDE.md").write_text("还没跟踪\n", encoding="utf-8")
    elif case == "ignored":
        (dot / "info").mkdir(exist_ok=True)
        (dot / "info" / "exclude").write_text("*\n", encoding="utf-8")
        for rel in (".gitignore", "AGENTS.md"):
            git(shop, "rm", "-q", "--cached", rel)
        git(shop, "commit", "-q", "-m", "不再跟踪")
    head, staged = git(shop, "rev-parse", "HEAD"), git(shop, "diff", "--cached")
    seen = preview(client, shop)
    assert words in seen["commit_problem"]
    done = confirm(client, shop, seen)
    assert not done["commit"] and done["uncommitted"] == seen["commit_problem"]
    assert git(shop, "rev-parse", "HEAD") == head and git(shop, "diff", "--cached") == staged  # 没有提交，暂存区也没动
    assert (shop / ".mcp.json").is_file() and done["project"]["name"] == "shop"  # 文件照写，照样接入
    assert len(done["manual"]) == (0 if case == "ignored" else 2)


def test_real_merge_conflict_is_not_committed(client, shop):
    git(shop, "checkout", "-q", "--", "app.py")
    branch = git(shop, "branch", "--show-current").strip()
    git(shop, "checkout", "-q", "-b", "side")
    (shop / "app.py").write_text("side\n", encoding="utf-8")
    git(shop, "commit", "-q", "-am", "side")
    git(shop, "checkout", "-q", branch)
    (shop / "app.py").write_text("main\n", encoding="utf-8")
    git(shop, "commit", "-q", "-am", "main")
    with pytest.raises(Exception):
        git(shop, "merge", "side")
    head = git(shop, "rev-parse", "HEAD")
    assert "正在合并" in confirm(client, shop, preview(client, shop))["uncommitted"]
    assert git(shop, "rev-parse", "HEAD") == head and (shop / ".git" / "MERGE_HEAD").exists()


def test_ignored_files_are_left_out_of_the_commit(client, shop):
    (shop / ".gitignore").write_text(".claude/\n", encoding="utf-8")
    git(shop, "commit", "-q", "-m", "忽略", "--", ".gitignore")
    seen = preview(client, shop)
    assert [f["path"] for f in seen["files"] if f["ignored"]] == [".claude/settings.json"] and not seen["commit_problem"]
    assert confirm(client, shop, seen)["commit"]
    assert (shop / ".claude" / "settings.json").is_file() and committed(shop) == {f["path"] for f in seen["files"]} - {".claude/settings.json"}


@pytest.mark.parametrize("first", [False, True])
def test_failed_commit_keeps_files_and_tells_how(client, shop, tmp_path, monkeypatch, first):
    """提交失败（例如钩子不让过）：暂存区撤回，文件留着，写明怎么手动提交。一次提交都没有的仓库也一样。"""
    path = empty_repo(tmp_path / "work" / "blank") if first else shop
    real = commit._git

    def refuse(at, args, timeout, data=None):
        if args[0] == "commit":
            raise NexusError("钩子不让过")
        return real(at, args, timeout, data)

    monkeypatch.setattr(commit, "_git", refuse)
    before, done = status(path), confirm(client, path, preview(client, path))
    assert not done["commit"] and "钩子不让过" in done["uncommitted"] and "已撤回" in done["uncommitted"]
    assert not git(path, "diff", "--cached", "--name-only") and (path / ".mcp.json").is_file()
    assert done["manual"][0].startswith(f'git -C "{path}" add -- ".mcp.json"') and done["manual"][1].startswith(f'git -C "{path}" commit -m ')
    assert before - {" M AGENTS.md", " M .gitignore"} <= status(path)
    assert done["project"]["name"] == path.name  # 照样登记和启动


def test_first_commit_of_an_empty_repository(client, tmp_path):
    path = empty_repo(tmp_path / "work" / "blank")
    git(path, "config", "user.name", "a")
    git(path, "config", "user.email", "a@example.com")
    seen = preview(client, path)
    assert confirm(client, path, seen)["commit"] and committed(path) == {f["path"] for f in seen["files"]}


@pytest.mark.host
def test_project_hooks_run(client, shop):
    hook = shop / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\necho hook-says-no >&2\nexit 1\n", encoding="utf-8", newline="\n")
    hook.chmod(0o755)
    done = confirm(client, shop, preview(client, shop))
    assert not done["commit"] and "hook-says-no" in done["uncommitted"]


def test_someone_else_stages_in_between(client, shop, monkeypatch):
    real = commit._paths

    def also(at, args, paths, timeout):
        real(at, args, paths, timeout)
        if args == ["add"]:
            git(shop, "add", "app.py")

    monkeypatch.setattr(commit, "_paths", also)
    done = confirm(client, shop, preview(client, shop))
    assert not done["commit"] and "app.py" in done["uncommitted"]
    assert git(shop, "diff", "--cached", "--name-only").split() == ["app.py"]  # 别人暂存的不动


def test_write_failure_can_be_continued(client, shop, nexus_data, monkeypatch):
    real = attach.write

    def broken(change):
        if change.path.name == "CLAUDE.md":
            raise PermissionError("只读")
        real(change)

    monkeypatch.setattr(attach, "write", broken)
    error = confirm(client, shop, preview(client, shop), code=400)["error"]
    assert "CLAUDE.md" in error and ".mcp.json" in error and "没有提交" in error
    assert not any(projects.path_of(i) == shop for i in projects.registry(nexus_data))
    monkeypatch.setattr(attach, "write", real)
    seen = preview(client, shop)
    assert {f["path"]: f["status"] for f in seen["files"]}[".mcp.json"] == "跳过"
    confirm(client, shop, seen)
    assert (shop / "CLAUDE.md").is_file()


# ---------- 登记和启动 ----------


def test_board_opens_without_restart(client, shop, nexus_data):
    assert client.get("/p/shop/api/ping").status_code == 404
    done = confirm(client, shop, preview(client, shop))
    assert done["project"]["status"] in ("starting", "running")
    wait_status(client, "shop", "running")
    assert client.get("/p/shop/api/ping").status_code == 200
    assert projects.registry(nexus_data)[-1] == {"name": "shop", "path": str(shop)}
    audit = json.loads((nexus_data / "project-audit.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert (audit["name"], audit["path"], audit["approver"]) == ("shop", str(shop), nx.HUMAN) and "via" not in audit
    assert "已经接入过" in preview(client, shop, code=400)["error"]


def test_listed_but_not_attached_is_replaced(client, shop, nexus_data, app, tmp_path):  # noqa: F811
    register(nexus_data, {"name": "My Shop", "path": str(shop), "template": "default"}, tmp_path / "gone")
    app.state.hub.children = app.state.hub.scan()
    assert [p["status"] for p in client.get("/api/hub/projects").json()["projects"]] == ["unattached", "missing"]
    seen = preview(client, shop)
    assert seen["name"] == "my-shop"  # 沿用登记的名称
    confirm(client, shop, seen)
    wait_status(client, "my-shop", "running")
    assert len(client.get("/api/hub/projects").json()["projects"]) == 2
    assert projects.registry(nexus_data) == [str(tmp_path / "gone"), {"name": "my-shop", "path": str(shop)}]


def test_custom_name_reaches_files_and_board(client, shop, app, nexus_data):  # noqa: F811
    done = confirm(client, shop, preview(client, shop, "New Store"), name="New Store")
    assert done["name"] == "new-store" and "nexus-new-store" in done["plugin"] and (shop / ".agents/plugins/nexus-new-store/plugin.json").is_file()
    assert '--name "new-store"' in (shop / BAT).read_text(encoding="utf-8")
    assert app.state.hub.find("new-store").args == ["--name", "new-store"]  # 子看板给出的 Antigravity 服务名和插件一致
    register(nexus_data, shop, {"name": "x", "path": str(shop.parent), "template": "default"})
    assert [c.args for c in app.state.hub.scan()] == [[], []]  # 其他登记方式的启动命令不变


def test_registration_failure_is_reported(client, shop, monkeypatch):
    def broken(*args):
        raise NexusError("登记表锁不上。")

    monkeypatch.setattr(projects, "register", broken)
    done = confirm(client, shop, preview(client, shop))
    assert done["commit"] and done["project"] is None and "登记表锁不上" in done["problem"] and BAT in done["problem"]


# ---------- 专用密钥和工作根目录 ----------


def test_key_needs_grant_and_work_root(client, app, dbp, shop, tmp_path, nexus_data):  # noqa: F811
    before = snapshot(shop)
    write_root(nexus_data, tmp_path / "work")
    seen = preview(client, shop)
    bare, granted = bearer(app, make_key(app, "Bare")[1]), bearer(app, make_key(app, "Helper", "project")[1])
    for r in (bare.post("/api/hub/attach/preview", json={"path": str(shop)}), bare.post("/api/hub/attach", json={"path": str(shop), "token": seen["token"]})):
        assert r.status_code == 403 and "授权" in r.json()["error"]
    asked = client.get("/api/state").json()["asks"]
    assert [(a["via"], a["name"], a["missing"]) for a in asked] == [("Bare", "添加项目", "没有「新建项目」授权")]

    outside = init_repo(tmp_path / "elsewhere" / "other")
    for root in (tmp_path / "work", ""):  # 在工作根目录外面；没有设置工作根目录
        write_root(nexus_data, root)
        path = outside if root else shop
        for r in (granted.post("/api/hub/attach/preview", json={"path": str(path)}), granted.post("/api/hub/attach", json={"path": str(path), "token": "x"})):
            assert r.status_code == 403 and "工作根目录" in r.json()["error"]
    assert client.get("/api/state").json()["asks"][-1]["missing"] == projects.OUTSIDE
    assert snapshot(shop) == before and not (outside / ".mcp.json").exists() and not events(dbp, "key_use")

    write_root(nexus_data, tmp_path / "work")
    assert preview(granted, shop) == seen
    assert not events(dbp, "key_use")  # 只看预览不算用了授权
    assert confirm(granted, shop, seen)["commit"]
    assert [e["detail"] for e in events(dbp, "key_use")] == ["新建项目"]
    assert json.loads((nexus_data / "project-audit.jsonl").read_text(encoding="utf-8").splitlines()[-1])["via"] == "Helper"
    assert preview(client, outside)["name"] == "other"  # 本人不受工作根目录限制


def test_only_owner_changes_work_root(client, app, tmp_path, nexus_data):  # noqa: F811
    root = tmp_path / "work"
    root.mkdir()
    everything = bearer(app, make_key(app, "Jarvis", "project")[1])
    r = everything.post("/api/hub/work-root", json={"root": str(root)})
    assert r.status_code == 403 and "只有本人" in r.json()["error"] and projects.work_root(nexus_data) == ""
    assert client.post("/api/hub/work-root", json={"root": f' "{root}" '}).json() == {"work_root": str(root)}
    state = client.get("/api/state").json()
    assert state["work_root"] == projects.work_root(nexus_data) == str(root)
    for bad, words in (("work", "完整绝对路径"), (str(tmp_path / "none"), "没有这个目录"), (str(nexus_data), "数据目录")):
        r = client.post("/api/hub/work-root", json={"root": bad})
        assert r.status_code == 400 and words in r.json()["error"]
    assert projects.work_root(nexus_data) == str(root)  # 没改成的不影响原来的
    assert client.post("/api/hub/work-root", json={"root": ""}).json() == {"work_root": ""} and projects.work_root(nexus_data) == ""


def test_chat_members_cannot_attach(client, shop, monkeypatch):
    seen = preview(client, shop)
    monkeypatch.setenv("NEXUS_CHAT", "1")
    assert "看板" in confirm(client, shop, seen, code=400)["error"] and not (shop / ".mcp.json").exists()


# ---------- 新建空项目（T-147，nexus/projects.py） ----------


def create(client, path, name="", code=200) -> dict:
    r = client.post("/api/hub/create", json={"path": str(path), "name": name})
    assert r.status_code == code, r.text
    return r.json()


def test_new_project_is_attached_committed_and_opened(client, app, tmp_path, nexus_data):  # noqa: F811
    """建好就能打开看板；写的文件和接入命令一样，都提交了；上一级目录没有时一起建。不受允许的工作根目录限制。"""
    path = tmp_path / "work" / "new" / "shop"
    done = create(client, f' "{path}" ')
    assert (done["name"], done["path"], done["uncommitted"], done["manual"], done["problem"]) == ("shop", str(path), "", [], "")
    assert done["commit"] == git(path, "rev-parse", "HEAD").strip() and git(path, "log", "--format=%s").splitlines() == ["初始化 RelayTern 项目"]
    assert done["project"]["status"] in ("starting", "running")
    wait_status(client, "shop", "running")
    assert client.get("/p/shop/api/ping").status_code == 200
    assert not status(path) and app.state.hub.find("shop").args == ["--name", "shop"]
    assert projects.registry(nexus_data)[-1] == {"name": "shop", "path": str(path)}
    audit = json.loads((nexus_data / "project-audit.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert (audit["name"], audit["path"], audit["approver"]) == ("shop", str(path), nx.HUMAN) and "成功" in audit["result"]
    other = empty_repo(tmp_path / "cli" / "shop")
    attach.attach(other, attach.PORT)
    files = committed(path)
    assert files == set(git(other, "ls-files", "--others", "--exclude-standard").split()) and ".mcp.json" in files
    for rel in files:
        assert (path / rel).read_text(encoding="utf-8").replace(path.as_posix(), other.as_posix()) == (other / rel).read_text(encoding="utf-8"), rel
    assert "已经接入过" in preview(client, path, code=400)["error"]


def test_new_project_board_takes_tasks_and_stays_clean(client, tmp_path):
    """用真的看板打开刚建好的项目：能建任务，之后 Git 里没有没提交的改动。"""
    path = tmp_path / "work" / "fresh"
    path.mkdir(parents=True)  # 已有的空目录也可以
    client.app.state.hub.command = lambda *_: ["no-such-program"]  # 这里只看真的看板，不启动假的
    create(client, path)
    db_path = path / "runtime" / "nexus.db"
    nx.init_db(db_path)
    mine = web.create_app(config.Config(project=path, db=db_path, agent=None, stale_min=45, web_port=8765))
    with board(mine) as c:
        assert c.post("/api/tasks", json={"title": "给 README 加一行说明", "spec": "加一行"}).status_code == 200
        assert [t["title"] for t in c.get("/api/state").json()["tasks"]] == ["给 README 加一行说明"]
    assert git(path, "status", "--porcelain", "--untracked-files=all") == ""


@pytest.mark.parametrize("body, message, manual, first, want", [
    ({}, "chore: 接入 RelayTern", False, "初始化 RelayTern 项目", "zh"), ({"lang": "en"}, "chore: connect RelayTern", True, "Set up the RelayTern project", "en")])
def test_language_follows_the_board_when_adding(client, shop, tmp_path, body, message, manual, first, want):
    """T-153：接入和新建时，AI 的回复语言和提交说明跟着当时的界面语言；页面不带 lang 就是中文，和以前一样。"""
    send = {"path": str(shop), "name": "", "commit": not manual, "token": preview(client, shop)["token"], **body}
    assert client.post("/api/hub/attach", json={**send, "lang": "fr"}).status_code == 422
    done = client.post("/api/hub/attach", json=send).json()
    assert done["problem"] == "" and reply.lang(shop / "runtime" / "nexus.db") == want
    if manual:
        assert f'commit -m "{message}" -- ' in done["manual"][1]
    else:
        assert git(shop, "log", "-1", "--format=%s").strip() == message
    path = tmp_path / "work" / "blank"
    client.app.state.hub.command = lambda _, port: fake(tmp_path, port)  # 假看板把 pid 和 starts 写在仓库外，避免影响下面的 git status
    assert client.post("/api/hub/create", json={"path": str(path), "name": "", **body}).json()["problem"] == ""
    assert git(path, "log", "--format=%s").strip() == first and reply.lang(path / "runtime" / "nexus.db") == want
    assert not git(path, "status", "--porcelain")  # 任务库不进 Git


@pytest.mark.parametrize("commit", [True, False])
@pytest.mark.parametrize("used, shown, message, want", [
    (None, "en", "chore: connect RelayTern", "en"),  # 没有任务库：跟界面语言
    ("zh", "en", "chore: 接入 RelayTern", "zh"), ("unset", "en", "chore: 接入 RelayTern", "zh"), ("old", "en", "chore: 接入 RelayTern", "zh"),
    ("en", "zh", "chore: connect RelayTern", "en")])
def test_attach_message_follows_the_project_not_the_board(client, shop, commit, used, shown, message, want):
    """已经有任务库的是用过的项目：重新接入时不改它的回复语言，提交说明和手动命令也按它的语言，没有设置过的是中文。"""
    store = reply.store(shop)
    if used in ("zh", "en"):
        reply.start(shop, used)
    elif used:
        nx.init_db(store)
        if used == "old":  # T-153 以前的任务库，没有 settings 表
            with closing(sqlite3.connect(store)) as conn, conn:
                conn.execute("DROP TABLE settings")
    send = {"path": str(shop), "name": "", "commit": commit, "token": preview(client, shop)["token"], "lang": shown}
    done = client.post("/api/hub/attach", json=send).json()
    assert done["problem"] == "" and bool(done["commit"]) == commit and reply.lang(store) == want
    if commit:
        assert git(shop, "log", "-1", "--format=%s").strip() == message
    else:
        assert f'commit -m "{message}" -- ' in done["manual"][1]


def test_new_project_name(client, tmp_path):
    path = tmp_path / "work" / "商店"
    assert "英文名" in create(client, path, code=400)["error"] and not path.parent.exists()
    done = create(client, path, "New Store")
    assert done["name"] == "new-store" and done["plugin"] == f'agy plugin install "{path.as_posix()}/.agents/plugins/nexus-new-store"'
    assert (path / ".agents/plugins/nexus-new-store/plugin.json").is_file() and '--name "new-store"' in (path / BAT).read_text(encoding="utf-8")


@pytest.mark.parametrize("case, words", [
    ("relative", "完整绝对路径"), ("occupied", "不是空目录"), ("file", "不是空目录"), ("home", "重叠"), ("data", "重叠"), ("dot-git", "保留目录"),
    ("duplicate", "已被其他项目使用"), ("hub-name", "已被其他项目使用"), ("install-name", "总入口"),("reserved", "保留名"), ("link", "联接点"), ("chat", "看板")])
def test_new_project_refuses_and_leaves_nothing(client, repo, tmp_path, nexus_data, monkeypatch, case, words):
    work, name = tmp_path / "work", ""
    work.mkdir()
    path = work / "shop"
    if case == "relative":
        path = "work/shop"
    elif case == "occupied":
        path.mkdir()
        (path / "keep.txt").write_text("留着\n", encoding="utf-8")
    elif case == "file":
        path.write_text("留着\n", encoding="utf-8")
    elif case in ("home", "data"):
        path = {"home": repo, "data": nexus_data}[case] / "inside"
    elif case == "dot-git":
        path = work / ".git" / "shop"
    elif case == "duplicate":  # 规范化以后一样的也算：同名的两个项目，总入口都不启动
        register(nexus_data, {"name": "My Shop", "path": str(work / "other")})
        name = "my_shop"
    elif case in ("hub-name", "install-name"):
        name = {"hub-name": repo, "install-name": attach.INSTALL}[case].name
    elif case == "reserved":
        name = "con"
    elif case == "link":
        monkeypatch.setattr(Path, "is_junction", lambda self: self == path)
    elif case == "chat":
        monkeypatch.setenv("NEXUS_CHAT", "1")
    before, listed = snapshot(tmp_path), projects.registry(nexus_data)
    assert words in create(client, path, name, 400)["error"]
    after = {k: v for k, v in snapshot(tmp_path).items() if not k.endswith(("project-audit.jsonl", "projects.lock"))}
    assert after == before and projects.registry(nexus_data) == listed


@pytest.mark.parametrize("step", ["add", "commit", "status"])
def test_new_project_rolls_back(client, tmp_path, nexus_data, monkeypatch, step):
    """新建到一半失败：新建的目录、临时目录和登记都不留，已经登记过的不受影响；处理好以后可以再建。"""
    real, path = projects._git, tmp_path / "work" / "new" / "shop"
    register(nexus_data, tmp_path / "gone")

    def broken(at, *args):
        if args[0] == step:
            raise NexusError("磁盘满了")
        return real(at, *args)

    monkeypatch.setattr(projects, "_git", broken)
    assert "磁盘满了" in create(client, path, code=400)["error"]
    assert not (tmp_path / "work").exists() and projects.registry(nexus_data) == [str(tmp_path / "gone")]
    monkeypatch.setattr(projects, "_git", real)
    assert create(client, path)["project"]["name"] == "shop"


def test_new_project_replaces_a_vanished_one(client, tmp_path, nexus_data):
    """登记过、目录后来被删掉的，可以在原处重新建，不会留下两条登记。"""
    path = tmp_path / "work" / "shop"
    register(nexus_data, {"name": "shop", "path": str(path), "template": "default"}, None)
    client.app.state.hub.children = client.app.state.hub.scan()
    create(client, path)
    wait_status(client, "shop", "running")
    assert projects.registry(nexus_data) == [None, {"name": "shop", "path": str(path)}]
    assert "已被其他项目使用" in create(client, path, code=400)["error"]


def test_new_project_reports_a_board_that_did_not_start(client, app, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(app.state.hub, "add", lambda path: (_ for _ in ()).throw(NexusError("登记表里没有。")))
    done = create(client, tmp_path / "work" / "shop")
    assert done["commit"] and done["project"] is None and "登记表里没有" in done["problem"]


def test_key_creates_only_inside_work_root(client, app, dbp, tmp_path, nexus_data):  # noqa: F811
    root = tmp_path / "work"
    root.mkdir()
    bare, granted = bearer(app, make_key(app, "Bare")[1]), bearer(app, make_key(app, "Helper", "project")[1])
    assert bare.post("/api/hub/create", json={"path": str(root / "a")}).status_code == 403
    for saved in ("", root):  # 没有设置工作根目录；在工作根目录外面
        write_root(nexus_data, saved)
        r = granted.post("/api/hub/create", json={"path": str(tmp_path / "elsewhere")})
        assert r.status_code == 403 and "工作根目录" in r.json()["error"]
    asked = client.get("/api/state").json()["asks"]
    assert [(a["via"], a["name"], a["missing"]) for a in asked] == [("Bare", "添加项目", "没有「新建项目」授权"), ("Helper", "添加项目", projects.OUTSIDE)]
    assert not list(root.iterdir()) and not (tmp_path / "elsewhere").exists()
    assert create(granted, root / "shop")["commit"] and [e["detail"] for e in events(dbp, "key_use")] == ["新建项目"]
    assert json.loads((nexus_data / "project-audit.jsonl").read_text(encoding="utf-8").splitlines()[-1])["via"] == "Helper"
    assert not client.get("/api/state").json()["asks"]  # 做成了，两条都去掉


def test_project_approved_on_another_board_is_adopted(client, app, tmp_path, nexus_data):  # noqa: F811
    """在项目自己的看板里批准新建的只登记，总入口巡查时加进来并启动，只启动一次；用旧办法登记的不加。"""
    hub, path = app.state.hub, tmp_path / "work" / "Demo App"
    write_root(nexus_data, tmp_path)
    old = {"name": "old", "path": str(tmp_path / "old"), "template": "default"}
    register(nexus_data, tmp_path / "bat", old)
    assert "启动它的看板" in projects.create_project(nexus_data, "codex", "演示", str(path), "default")
    assert projects.registry(nexus_data)[-1] == {"name": "演示", "path": str(path)}
    projects.adopt(hub)
    projects.adopt(hub)
    assert [c.name for c in hub.children] == ["demo-app"] and hub.children[0].args == ["--name", "demo-app"]
    wait_status(client, "demo-app", "running")
    projects.adopt(hub)
    assert len((path / "starts").read_text().splitlines()) == 1
    (nexus_data / "projects.json").write_text("{", encoding="utf-8")
    projects.adopt(hub)  # 登记表读不了：照常巡查，不出错


def starts(path) -> int:
    return len((path / "starts").read_text().splitlines())


@pytest.mark.parametrize("how", ["chat", "copied", "command"])
def test_vanished_project_opens_after_it_is_back(client, app, tmp_path, nexus_data, how):  # noqa: F811
    """T-149：登记过、总入口启动时目录不在的，在原处重新建好以后，巡查时就启动，不用重启总入口；只启动一次。"""
    hub, path = app.state.hub, tmp_path / "work" / "shop"
    write_root(nexus_data, tmp_path)
    register(nexus_data, *([path] if how == "copied" else [{"name": "shop", "path": str(path)}]), tmp_path / "gone")
    hub.children = hub.scan()
    projects.adopt(hub)
    assert [(c.name, c.status) for c in hub.children] == [("shop", "missing"), ("gone", "missing")]
    assert client.get("/p/shop/api/ping").status_code == 503
    if how == "chat":  # 在项目看板的群聊里批准，换了名称
        projects.create_project(nexus_data, "codex", "New Shop", str(path), "default")
    else:  # 恢复备份、重新克隆，或者重新建仓库再运行接入命令：没接入完的时候不启动
        path.mkdir(parents=True)
        projects.adopt(hub)
        empty_repo(path)
        projects.adopt(hub)
        assert hub.find("shop").status == "missing"
        if how == "command":  # 这时候重启过总入口，显示未接入
            hub.children = hub.scan()
            assert hub.find("shop").status == "unattached"
        attach.attach(path, attach.PORT)
    projects.adopt(hub)
    projects.adopt(hub)
    name = "new-shop" if how == "chat" else "shop"
    wait_status(client, name, "running")
    projects.adopt(hub)
    assert client.get(f"/p/{name}/api/ping").status_code == 200 and starts(path) == 1
    assert sorted(c.name for c in hub.children) == sorted(["gone", name])
    assert hub.find(name).args == ([] if how == "copied" else ["--name", name])


@pytest.mark.skipif(os.name != "nt", reason="依赖 Windows 删除后重建目录时分配不同的目录编号，其他系统可能复用原编号")
@pytest.mark.parametrize("where", ["form", "chat"])
def test_project_recreated_while_its_board_is_open(client, app, tmp_path, nexus_data, where):  # noqa: F811
    """看板开着的时候目录被删掉，又在原处新建：原来的看板连的是没了的任务库，换成新的。只是巡查、目录没换过时不重新启动。"""
    hub, path = app.state.hub, tmp_path / "work" / "shop"
    write_root(nexus_data, tmp_path)
    create(client, path)
    wait_status(client, "shop", "running")
    old = hub.find("shop")
    projects.adopt(hub)
    assert hub.find("shop") is old and starts(path) == 1
    remove_tree(path)
    projects.adopt(hub)
    assert hub.find("shop") is old and old.proc.poll() is None  # 目录还没回来：不动它，可能只是磁盘暂时断开
    if where == "form":
        create(client, path)
    else:
        projects.create_project(nexus_data, "codex", "shop", str(path), "default")
        projects.adopt(hub)
    wait_status(client, "shop", "running")
    assert hub.find("shop") is not old and old.proc.poll() is not None and starts(path) == 1
    assert client.get("/p/shop/api/ping").status_code == 200


def test_project_removed_from_the_list_is_not_started(client, app, tmp_path, nexus_data):  # noqa: F811
    """登记表里已经去掉的，目录回来了也不启动，也不耽误别的项目。"""
    hub, path, other = app.state.hub, tmp_path / "work" / "shop", tmp_path / "work" / "other"
    register(nexus_data, path, other)
    hub.children = hub.scan()
    register(nexus_data, other)
    for p in (path, other):
        attach.attach(empty_repo(p), attach.PORT)
    projects.adopt(hub)
    wait_status(client, "other", "running")
    assert hub.find("shop").status == "missing" and not (path / "starts").exists()


def test_line_budget():
    size = {p: len(Path(m.__file__).read_text(encoding="utf-8").splitlines()) for p, m in (("setup", setup), ("projects", projects))}
    assert size["setup"] <= 220 and size["projects"] <= 365  # CONFIRMED.md「安装和首次使用向导」；projects.py 见「英文界面」
