"""人工审查 GET。只在临时仓库中准备基线树，无需提交或启动调度器。"""

import hashlib
import os
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from nexus import commit, config, db, diff, integrity, web
from nexus.gitops import Git

from .conftest import board, copied, git

URL = "/api/tasks/T-001/diff"


def review_repo(root: Path) -> None:
    git(root, "init", "-q")
    git(root, "config", "core.autocrlf", "false")
    (root / "app.py").write_bytes(b"a\nold\nc\n")
    (root / "gone.txt").write_bytes(b"bye\n")
    (root / "same.txt").write_bytes(b"unchanged\n")
    (root / "image.bin").write_bytes(b"\0before")
    git(root, "add", ".")


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = copied(tmp_path / "review", review_repo)
    tree = git(root, "write-tree").strip()

    # 用固定的树替代 HEAD。其余参数、工作区、索引、diff 和哈希计算都走真实 Git。
    run = subprocess.run

    def with_tree(cmd, **kw):
        if Path(cmd[0]).stem == "git" and kw.get("cwd") == root:
            cmd = [tree if arg == "HEAD" else arg for arg in cmd]
            if "--cached" in cmd:
                cmd.insert(cmd.index("--cached") + 1, tree)
        return run(cmd, **kw)

    monkeypatch.setattr(subprocess, "run", with_tree)
    monkeypatch.setattr(Git, "head", lambda self: tree)
    return root


@pytest.fixture
def client(project, dbp, monkeypatch):
    db.create_task(dbp, "审查  改动", "规格")
    chat = SimpleNamespace(data=SimpleNamespace(root=project.parent), general=False)
    monkeypatch.setattr(web.chat_routes, "mount", lambda *args: chat)
    monkeypatch.setattr(web.auto_routes, "mount", lambda *args: None)
    with board(web.create_app(config.Config(project, dbp, None, 45, 8765))) as c:
        yield c


def approve(project, dbp):
    saved = integrity.dumps(integrity.manifest(Git(project)))
    with db._tx(dbp) as conn:
        conn.execute("UPDATE tasks SET status='approve', implementers='codex', approve_manifest=? WHERE id=1", (saved,))
        db._note(conn, 1, "claude", "summary", "核对通过")
        db._event(conn, 1, "claude", "review_pass", "reviewing", "approve")


def file(client, path):
    r = client.get(URL + "/file", params={"path": path})
    assert r.status_code == 200, r.text
    return r.json()


def test_approve_and_exact_paths(client, project, dbp):
    for url in (URL, URL + "/file?path=app.py"):
        r = client.get(url)
        assert r.status_code == 409 and "待人工确认" in r.text
    (project / "app.py").write_bytes(b"new")
    approve(project, dbp)
    for path in ("../app.py", "./app.py", str(project / "app.py"), "APP.py", "same.txt", "app.py ", "", "*"):
        assert client.get(URL + "/file", params={"path": path}).status_code == 404


def test_summary_and_lines(client, project, dbp):
    (project / "app.py").write_bytes(b"a\nnew\nc\n")
    (project / "gone.txt").unlink()
    (project / "image.bin").write_bytes(b"\0after")
    (project / "new.bin").write_bytes(b"secret\0x")
    name = "新增 [a] &+.txt"
    (project / name).write_bytes(b"first\r\n\xff")
    approve(project, dbp)
    data = client.get(URL).json()
    assert data["message"] == "feat: 审查 改动 (T-001)" and not data["problems"]
    assert data["reviewer"] == "claude" and data["summary"] == "核对通过"
    assert {f["path"]: (f["status"], f["added"], f["removed"], f["binary"]) for f in data["files"]} == {
        "app.py": ("修改", 1, 1, False), "gone.txt": ("删除", 0, 1, False), name: ("新增", 2, 0, False),
        "image.bin": ("修改", 0, 0, True), "new.bin": ("新增", 0, 0, True)}
    lines = file(client, "app.py")["lines"]
    assert lines[0]["kind"] == "hunk" and lines[0]["text"].startswith("@@")
    assert [(l["kind"], l["old"], l["new"], l["text"]) for l in lines[1:]] == [
        ("ctx", 1, 1, "a"), ("del", 2, None, "old"), ("add", None, 2, "new"), ("ctx", 3, 3, "c")]
    assert file(client, "gone.txt")["lines"][-1] == dict(kind="del", old=1, new=None, text="bye")
    assert file(client, name)["lines"] == [dict(kind="add", old=None, new=1, text="first"),
                                           dict(kind="add", old=None, new=2, text="\ufffd")]
    for path in ("image.bin", "new.bin"):
        binary = file(client, path)
        assert binary["binary"] and binary["lines"] == []


def test_problems_and_version(client, project, dbp):
    (project / "new").write_bytes(b"one")
    approve(project, dbp)
    first = client.get(URL).json()
    (project / "new").write_bytes(b"two")
    second = client.get(URL).json()
    assert first["version"] == second["version"]
    assert second["problems"] == commit.preview(dbp, Git(project), 1)["problems"] != []
    approve(project, dbp)
    assert first["version"] != client.get(URL).json()["version"]


def test_limits(client, project, dbp, monkeypatch):
    for name in ("app.py", "new"):
        (project / name).write_bytes(b"row\n" * 3001)
    (project / "large").write_bytes(b"x" * (diff.MAX_BYTES + 1))
    approve(project, dbp)
    for name in ("app.py", "new"):
        content = file(client, name)
        assert content["truncated"] and len(content["lines"]) == 3000
    assert file(client, "new")["lines"][-1]["new"] == 3000
    real_open = os.open

    def guarded_open(path, *args, **kwargs):
        assert path != project / "large"
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", guarded_open)
    large = file(client, "large")
    assert large["truncated"] and large["lines"] == []


def test_link(client, project, dbp):
    try:
        (project / "link").symlink_to("same.txt")
    except OSError as e:
        if os.name == "nt":
            pytest.skip(f"Windows 无法创建链接：{e}")
        raise
    approve(project, dbp)
    lines = file(client, "link")["lines"]
    assert len(lines) == 1 and "符号链接" in lines[0]["text"] and "unchanged" not in str(lines)


def test_link_replacement_never_reads_target(client, project, dbp, monkeypatch):
    """模拟通过评审后换成链接，在没有创建链接权限的 Windows 上也检查分支。"""
    path = project / "new.txt"
    path.write_bytes(b"private")
    approve(project, dbp)
    lstat = Path.lstat
    monkeypatch.setattr(Path, "lstat", lambda p: SimpleNamespace(st_mode=stat.S_IFLNK) if p == path else lstat(p))
    readlink = os.readlink
    monkeypatch.setattr(os, "readlink", lambda p: "same.txt" if p == path else readlink(p))
    lines = file(client, path.name)["lines"]
    assert len(lines) == 1 and lines[0]["text"] == "符号链接 → same.txt"


def test_read_only(client, project, dbp, monkeypatch):
    (project / "app.py").write_bytes(b"changed")
    (project / "new").write_bytes(b"added")
    approve(project, dbp)

    def snapshot():
        files = {p.relative_to(project): (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).digest())
                 for p in project.rglob("*") if p.is_file()}
        return Git(project).status(), (project / ".git/index").stat().st_mtime_ns, files

    before = snapshot()
    run = subprocess.run
    calls = []

    def record(cmd, **kw):
        calls.append((cmd, kw["env"]["GIT_TERMINAL_PROMPT"]))
        return run(cmd, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", record)
        assert client.get(URL).status_code == 200
        file(client, "app.py")
        file(client, "new")
    assert calls
    for cmd, prompt in calls:
        assert prompt == "0" and "--no-optional-locks" in cmd and "core.quotepath=false" in cmd
        if "diff" in cmd:
            assert {"--no-color", "--no-ext-diff", "--no-textconv"} <= set(cmd)
    assert snapshot() == before


def test_git_error(client, project, dbp, monkeypatch):
    (project / "app.py").write_bytes(b"changed")
    approve(project, dbp)

    def broken(*args, **kw):
        raise OSError("test failure")

    monkeypatch.setattr(subprocess, "run", broken)
    for url in (URL, URL + "/file?path=app.py"):
        r = client.get(url)
        assert r.status_code == 400 and "无法执行 git" in r.json()["error"]
