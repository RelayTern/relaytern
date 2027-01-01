"""Git 页只读接口（T-048）：/api/git/overview、/api/git/log。临时仓库 + 本地裸仓库当远程，不联网。"""

import hashlib
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from nexus import config, exe, gitinfo, web
from nexus.gitops import Git

from .conftest import board, commit_all, git, init_repo

needs_push = pytest.mark.host  # tracked() 要真的 git push 到本地裸仓库，git 靠 sh 启动接收的一端，沙箱里启动不了 sh


@pytest.fixture
def project(tmp_path):
    return init_repo(tmp_path / "proj")


@pytest.fixture
def client(project, dbp, monkeypatch):
    chat = SimpleNamespace(data=SimpleNamespace(root=project.parent), general=False)
    monkeypatch.setattr(web.chat_routes, "mount", lambda *args: chat)
    monkeypatch.setattr(web.auto_routes, "mount", lambda *args: None)
    with board(web.create_app(config.Config(project, dbp, None, 45, 8765))) as c:
        yield c


def tracked(project, tmp_path):
    """本地裸仓库当 origin，当前分支推上去并设为上游。"""
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    git(project, "remote", "add", "origin", str(remote))
    git(project, "push", "-q", "--no-verify", "-u", "origin", "HEAD")
    return remote


def get(client, url, status=200):
    r = client.get(url)
    assert r.status_code == status, r.text
    return r.json()


def commit(project, name):
    (project / name).write_text(name, encoding="utf-8")
    commit_all(project, "提交 " + name)


def test_no_remote(client):
    o = get(client, "/api/git/overview")
    assert o["upstream"] is None and o["remote_url"] is None and o["auth"] == "unknown" and o["ahead"] == 0
    assert any("没有配置远程仓库" in p for p in o["problems"]) and any("没有设置上游" in p for p in o["problems"])
    assert o["head"]["subject"] == "init" and re.fullmatch(r"[0-9a-f]{4,}", o["head"]["hash"])
    assert o["user_name"] == "Nexus Test" and o["user_email"] == "nexus-test@example.invalid" and o["dirty"] == 0
    commits = get(client, "/api/git/log")["commits"]
    assert [c["pushed"] for c in commits] == [None]


def test_no_upstream(client, project, tmp_path):
    git(project, "remote", "add", "origin", "https://example.com/o/r.git")
    o = get(client, "/api/git/overview")
    assert o["upstream"] is None and o["remote_url"] == "https://example.com/o/r.git" and o["auth"] == "https"
    assert not any("远程仓库" in p for p in o["problems"]) and any("没有设置上游" in p for p in o["problems"])
    commit(project, "b.txt")
    log = get(client, "/api/git/log")
    assert log["upstream"] is None and [c["pushed"] for c in log["commits"]] == [None, None]
    assert log["problem"] is None  # 没有上游是正常情况，不算比较失败


@needs_push
def test_https_credentials_removed(client, project, tmp_path):
    tracked(project, tmp_path)
    git(project, "remote", "set-url", "origin", "https://alice:s3cret-pass@example.com/o/r.git")
    r = client.get("/api/git/overview")
    assert r.status_code == 200 and "s3cret" not in r.text and "alice" not in r.text
    o = r.json()
    assert o["remote_url"] == "https://example.com/o/r.git" and o["auth"] == "https" and o["upstream"]
    assert gitinfo.clean_url("https://ghp_" + "a" * 36 + "@github.com/o/r") == "https://github.com/o/r"
    assert gitinfo.clean_url("ssh://git:pw@host/x") == "ssh://git@host/x"


@needs_push
@pytest.mark.parametrize("url", ["git@github.com:o/r.git", "ssh://git@example.com:2222/o/r.git"])
def test_ssh(client, project, tmp_path, url):
    tracked(project, tmp_path)
    git(project, "remote", "set-url", "origin", url)
    o = get(client, "/api/git/overview")
    assert o["auth"] == "ssh" and o["remote_url"] == url


def test_auth_kinds():
    assert gitinfo.auth("http://example.com/r") == gitinfo.auth("C:/repo") == gitinfo.auth("/srv/r.git") == "unknown"
    assert gitinfo.auth(None) == "unknown" and gitinfo.auth("example.com:o/r") == "ssh"


def test_dirty_and_untracked(client, project):
    (project / "app.py").write_text("changed\n", encoding="utf-8")
    (project / "dir").mkdir()
    (project / "dir" / "a.txt").write_text("a", encoding="utf-8")
    (project / "b.txt").write_text("b", encoding="utf-8")
    (project / "ignored.log").write_text("x", encoding="utf-8")
    assert get(client, "/api/git/overview")["dirty"] == 3
    git(project, "add", "b.txt")
    git(project, "commit", "-q", "--no-verify", "-m", "b")
    git(project, "mv", "b.txt", "renamed.txt")  # 重命名条目带两个路径，只算一个
    assert get(client, "/api/git/overview")["dirty"] == 3


def test_user_name_unset(client, project, tmp_path, monkeypatch):
    empty = tmp_path / "empty.gitconfig"
    empty.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    git(project, "config", "--unset", "user.name")
    o = get(client, "/api/git/overview")
    assert o["user_name"] is None and o["user_email"] == "nexus-test@example.invalid"


@pytest.mark.parametrize("limit", ["0", "51", "-1", "abc", "1.5", "", " 5", "9" * 5000, "２"])
def test_limit_invalid(client, limit):
    r = client.get("/api/git/log", params={"limit": limit})
    assert r.status_code == 400 and "1–50" in r.json()["detail"]


def test_limit_valid(client, project):
    for i in range(3):
        commit(project, f"{i}.txt")
    assert len(get(client, "/api/git/log")["commits"]) == 4 and get(client, "/api/git/log")["limit"] == 20
    assert [c["subject"] for c in get(client, "/api/git/log?limit=2")["commits"]] == ["提交 2.txt", "提交 1.txt"]
    assert get(client, "/api/git/log?limit=50")["limit"] == 50


@needs_push
def test_pushed_flags(client, project, tmp_path):
    remote = tracked(project, tmp_path)
    commit(project, "a.txt")
    commit(project, "b.txt")
    o = get(client, "/api/git/overview")
    assert (o["ahead"], o["behind"], o["problems"]) == (2, 0, [])
    log = get(client, "/api/git/log")
    commits = log["commits"]
    assert [c["pushed"] for c in commits] == [False, False, True] and log["problem"] is None
    assert [c["author"] for c in commits] == ["Nexus Test"] * 3
    assert all(re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d([+-]\d\d:\d\d|Z)", c["time"]) for c in commits)
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(remote), str(other))
    git(other, "config", "user.name", "Other")
    git(other, "config", "user.email", "other@example.invalid")
    commit(other, "c.txt")
    git(other, "push", "-q", "--no-verify")
    git(project, "fetch", "-q")
    o = get(client, "/api/git/overview")
    assert (o["ahead"], o["behind"]) == (2, 1) and any("拉取" in p for p in o["problems"])
    assert [c["pushed"] for c in get(client, "/api/git/log?limit=1")["commits"]] == [False]


@needs_push
def test_upstream_without_tracking_ref(client, project, tmp_path):
    tracked(project, tmp_path)
    branch = git(project, "symbolic-ref", "--short", "HEAD").strip()
    git(project, "update-ref", "-d", f"refs/remotes/origin/{branch}")
    log = get(client, "/api/git/log")  # 有上游但比较失败：仍返回提交，pushed 为未知，并给出中文原因
    assert [c["pushed"] for c in log["commits"]] == [None] and log["upstream"]
    assert log["problem"].startswith("无法判断提交是否已推送：") and len(log["problem"]) > len("无法判断提交是否已推送：")
    assert any("无法比较" in p for p in get(client, "/api/git/overview")["problems"])


@needs_push
def test_compare_error_is_sanitized(client, project, tmp_path, monkeypatch):
    """比较失败的原因经过 push._safe 脱敏：地址里的账号密码不会出现在响应里。"""
    tracked(project, tmp_path)
    real = gitinfo.ReviewGit._text

    def failing(self, *args):
        if "@{upstream}..HEAD" in args:
            raise gitinfo.NexusError("fatal: could not read https://alice:s3cret@example.com/o/r.git")
        return real(self, *args)

    monkeypatch.setattr(gitinfo.ReviewGit, "_text", failing)
    r = client.get("/api/git/log")
    assert r.status_code == 200 and "s3cret" not in r.text
    assert r.json()["problem"].startswith("无法判断提交是否已推送：fatal")


def test_git_error(client, project, tmp_path, monkeypatch):
    def broken(*args, **kw):
        raise OSError("test failure")

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", broken)
        o = get(client, "/api/git/overview")
        assert o["problems"] and o["head"] is None and o["dirty"] is None
        assert any("读取工作区状态失败" in p for p in o["problems"])
        r = client.get("/api/git/log")
        assert r.status_code == 400 and "读取提交历史失败" in r.json()["error"]
    empty = tmp_path / "empty"
    git(tmp_path, "init", "-q", str(empty))  # 还没有提交
    r = board(web.create_app(config.Config(empty, project.parent / "x.db", None, 45, 8765))).get("/api/git/log")
    assert r.status_code == 400 and "读取提交历史失败" in r.json()["error"]


@needs_push
def test_read_only(client, project, tmp_path, monkeypatch):
    tracked(project, tmp_path)
    commit(project, "a.txt")
    (project / "app.py").write_text("changed\n", encoding="utf-8")
    (project / "new.txt").write_text("new", encoding="utf-8")

    def snapshot():
        files = {p.relative_to(project): (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).digest())
                 for p in project.rglob("*") if p.is_file()}
        return Git(project).status(), files

    before = snapshot()
    run, calls = subprocess.run, []

    def record(cmd, **kw):
        calls.append((cmd, kw["env"]))
        return run(cmd, **kw)

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", record)
        for _ in range(2):
            get(client, "/api/git/overview")
            get(client, "/api/git/log?limit=50")
    assert calls
    for cmd, env in calls:
        assert cmd[0] == exe.git(project) and "--no-optional-locks" in cmd and "core.hooksPath=/dev/null" in cmd
        assert env["GIT_TERMINAL_PROMPT"] == "0" and env["GIT_OPTIONAL_LOCKS"] == "0"
        assert not any("credential" in arg.lower() for arg in cmd)
        assert not {"push", "fetch", "pull", "add", "commit", "reset", "update-index"} & set(cmd)
        if "log" in cmd:
            assert "--no-show-signature" in cmd
    assert snapshot() == before


def test_line_budget():
    """CONFIRMED.md T-048：nexus/gitinfo.py 不超过 150 行。"""
    assert len(Path(gitinfo.__file__).read_text(encoding="utf-8").splitlines()) <= 150
