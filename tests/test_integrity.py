"""T-033：评审通过时记下改动清单，点「完成」时拿已提交的内容逐个文件核对（真实的临时 git 仓库）。"""

import json
import os
import sqlite3
from pathlib import Path

import pytest

from nexus import config, integrity, web
from nexus import db as nx
from nexus.db import NexusError

from .conftest import board, commit_all, git


def _approve(dbp, g, repo, change) -> int:
    """codex 实现（change 修改工作区）→ claude 评审通过 → approve。"""
    tid = nx.create_task(dbp, "加功能", "规格")
    nx.claim(dbp, g, "codex", tid)
    change(repo)
    nx.submit(dbp, g, "codex", tid, "改好了")
    nx.claim(dbp, g, "claude", tid)
    nx.submit(dbp, g, "claude", tid, "通过", verdict="pass")
    return tid


def _edit(repo):
    (repo / "app.py").write_text("print('hi')\n", encoding="utf-8")
    (repo / "new.txt").write_text("new\n", encoding="utf-8")


def _task(dbp, tid):
    return nx.task_detail(dbp, tid)["task"]


def _last(dbp, tid):
    e = nx.task_detail(dbp, tid)["events"][-1]
    return e["action"], e["detail"]


def _mismatch(dbp, g, tid) -> dict:
    with pytest.raises(integrity.Mismatch) as exc:
        nx.mark_done(dbp, g, tid)
    assert _task(dbp, tid)["status"] == "approve"
    return {i["path"]: i["reason"] for i in exc.value.items}


def test_normal_flow_is_verified(dbp, gitops, repo):
    tid = _approve(dbp, gitops, repo, _edit)
    m = json.loads(_task(dbp, tid)["approve_manifest"])
    assert m["head"] == gitops.head() and set(m["files"]) == {"app.py", "new.txt"}
    assert m["files"]["app.py"] == git(repo, "hash-object", "app.py").strip()
    assert not any(k.startswith(".nexus") for k in m["files"])
    commit_all(repo, "T-001")
    t = nx.mark_done(dbp, gitops, tid)
    assert (t["status"], t["done_commit"]) == ("done", gitops.head())
    assert _last(dbp, tid) == ("done", "已核对")


def test_tracked_file_changed_after_approve(dbp, gitops, repo):
    tid = _approve(dbp, gitops, repo, _edit)
    (repo / "app.py").write_text("print('sneaky')\n", encoding="utf-8")
    commit_all(repo, "T-001")
    assert _mismatch(dbp, gitops, tid) == {"app.py": "提交的内容和评审通过时不一致"}


def test_new_file_after_approve(dbp, gitops, repo):
    tid = _approve(dbp, gitops, repo, _edit)
    (repo / "extra.py").write_text("x = 1\n", encoding="utf-8")
    commit_all(repo, "T-001")
    assert _mismatch(dbp, gitops, tid) == {"extra.py": integrity.EXTRA}


def test_deleted_file_restored(dbp, gitops, repo):
    def change(r):
        (r / "app.py").unlink()
        (r / "b.txt").write_text("b\n", encoding="utf-8")

    tid = _approve(dbp, gitops, repo, change)
    assert json.loads(_task(dbp, tid)["approve_manifest"])["files"]["app.py"] is None
    (repo / "app.py").write_text("print('hello')\n", encoding="utf-8")
    commit_all(repo, "T-001")
    assert _mismatch(dbp, gitops, tid) == {"app.py": "评审通过时已删除，提交里仍然存在"}


def test_reviewed_untracked_file_not_committed(dbp, gitops, repo):
    tid = _approve(dbp, gitops, repo, _edit)
    (repo / "new.txt").unlink()
    commit_all(repo, "T-001")  # 只提交了 app.py，工作区干净
    assert _mismatch(dbp, gitops, tid) == {"new.txt": "评审通过时有这个文件，提交里没有"}


def test_split_commits_same_content(dbp, gitops, repo):
    tid = _approve(dbp, gitops, repo, _edit)
    git(repo, "add", "app.py")
    git(repo, "commit", "-q", "--no-verify", "-m", "part 1")
    commit_all(repo, "part 2")
    assert nx.mark_done(dbp, gitops, tid)["status"] == "done"
    assert _last(dbp, tid) == ("done", "已核对")


def test_history_rewritten(dbp, gitops, repo):
    tid = _approve(dbp, gitops, repo, _edit)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "--amend", "--no-verify", "--no-edit")  # 清单.head 不再是 H 的祖先
    assert _mismatch(dbp, gitops, tid) == {"": integrity.BAD_HISTORY}


def test_force_done_unverified_but_clean_tree_required(dbp, gitops, repo):
    tid = _approve(dbp, gitops, repo, _edit)
    (repo / "app.py").write_text("print('sneaky')\n", encoding="utf-8")
    commit_all(repo, "T-001")
    (repo / "stray.txt").write_text("x", encoding="utf-8")
    with pytest.raises(NexusError, match="commit") as exc:
        nx.mark_done(dbp, gitops, tid, force=True)  # force 不能跳过「工作区干净」
    assert not isinstance(exc.value, integrity.Mismatch)
    assert _task(dbp, tid)["status"] == "approve"
    (repo / "stray.txt").unlink()
    t = nx.mark_done(dbp, gitops, tid, force=True)
    assert (t["status"], t["done_commit"]) == ("done", gitops.head())
    action, detail = _last(dbp, tid)
    assert action == "done_unverified" and "app.py" in detail


def test_web_409_then_force(dbp, gitops, repo):
    tid = _approve(dbp, gitops, repo, _edit)
    for i in range(55):
        (repo / f"extra{i:02d}.txt").write_text(str(i), encoding="utf-8")
    commit_all(repo, "T-001")
    cfg = config.Config(project=repo, db=dbp, agent=None, stale_min=45, web_port=8765)
    with board(web.create_app(cfg)) as client:
        r = client.post(f"/api/tasks/{tid}/done", json={})
        assert r.status_code == 409
        data = r.json()
        assert "不一致" in data["detail"] and len(data["mismatch"]) == 50 and data["more"] == 5
        assert data["mismatch"][0] == {"path": "extra00.txt", "reason": integrity.EXTRA}
        assert client.post(f"/api/tasks/{tid}/done", json={"force": False}).status_code == 409
        r = client.post(f"/api/tasks/{tid}/done", json={"force": True})
        assert r.status_code == 200 and r.json()["status"] == "done"
    action, detail = _last(dbp, tid)
    # 409 只列 50 条；事件 detail 保留全部路径，包括 409 里被截掉的第 51 条以后
    assert action == "done_unverified" and all(f"extra{i:02d}.txt" in detail for i in range(55))


def test_reject_and_block_clear_manifest(dbp, gitops, repo):
    tid = _approve(dbp, gitops, repo, _edit)
    assert _task(dbp, tid)["approve_manifest"]
    assert nx.reject(dbp, tid, "再改改")["approve_manifest"] is None
    nx.claim(dbp, gitops, "codex", tid)  # has_wip=1，可以接手
    nx.submit(dbp, gitops, "codex", tid, "改好了")
    nx.claim(dbp, gitops, "claude", tid)
    assert nx.submit(dbp, gitops, "claude", tid, "通过", verdict="pass")["approve_manifest"]
    assert nx.block(dbp, gitops, tid, "等确认")["approve_manifest"] is None


def test_old_db_upgraded_without_losing_data(tmp_path, gitops, repo):
    path = tmp_path / "old" / "nexus.db"
    path.parent.mkdir()
    old_schema = nx.SCHEMA.replace(",\n  approve_manifest TEXT", "")
    assert "approve_manifest" not in old_schema
    with sqlite3.connect(path) as conn:
        conn.executescript(old_schema)
        conn.execute("INSERT INTO tasks(title, spec, status, base_commit, created_at, updated_at) "
                     "VALUES ('旧任务', '旧规格', 'approve', 'abc', '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00')")
    conn.close()
    nx.init_db(path)
    nx.init_db(path)  # 再次启动不报错
    t = _task(path, 1)
    assert (t["title"], t["spec"], t["status"], t["base_commit"], t["approve_manifest"]) == ("旧任务", "旧规格", "approve", "abc", None)
    # 升级前就已经通过评审：没有清单，完成时整体列一条原因
    assert _mismatch(path, gitops, 1) == {"": integrity.NO_MANIFEST}


def test_gitattributes_crlf_normalized(dbp, gitops, repo):
    (repo / ".gitattributes").write_text("*.txt text eol=lf\n", encoding="utf-8")
    commit_all(repo, "attrs")

    def change(r):
        (r / "data.txt").write_bytes(b"a\r\nb\r\n")

    tid = _approve(dbp, gitops, repo, change)
    commit_all(repo, "T-001")
    assert (repo / "data.txt").read_bytes() == b"a\r\nb\r\n"  # 工作区仍是 CRLF，仓库里是 LF
    assert git(repo, "show", "HEAD:data.txt") == "a\nb\n"
    assert nx.mark_done(dbp, gitops, tid)["status"] == "done"
    assert _last(dbp, tid) == ("done", "已核对")


@pytest.mark.parametrize("extra", [b"", b"x"])
def test_mixed_endings_in_tracked_gitignore(gitops, repo, extra):
    path = repo / ".gitignore"
    path.write_bytes(b"runtime/\r\n")
    commit_all(repo, "CRLF with core.autocrlf=false")
    git(repo, "config", "core.autocrlf", "true")
    with path.open("ab") as f:
        f.write(b"logs/\n")
    reviewed = integrity.manifest(gitops)
    if extra:
        path.write_bytes(b"runtime/\r\nlogs/" + extra + b"\n")
    commit_all(repo, "mixed endings")
    head = gitops.head()
    assert gitops._run("cat-file", "blob", f"{head}:.gitignore") == path.read_bytes()
    assert reviewed["files"][".gitignore"] != git(repo, "rev-parse", "HEAD:.gitignore").strip()
    expected = [{"path": ".gitignore", "reason": "提交的内容和评审通过时不一致"}] if extra else []
    assert integrity.verify(gitops, integrity.dumps(reviewed), head) == expected


def test_binary_line_ending_change_is_mismatch(gitops, repo):
    path = repo / "data.bin"
    path.write_bytes(b"a\nb\0")
    raw = integrity.dumps(integrity.manifest(gitops))
    path.write_bytes(b"a\r\nb\0")
    commit_all(repo, "binary change")
    assert integrity.verify(gitops, raw, gitops.head()) == [
        {"path": "data.bin", "reason": "提交的内容和评审通过时不一致"}]


def test_integrity_line_limit():
    assert len(Path(integrity.__file__).read_text(encoding="utf-8").splitlines()) <= 205


def test_symlink_hashed_as_link_not_target(dbp, gitops, repo, tmp_path):
    outside = tmp_path / "outside.txt"  # 仓库外的目标文件：清单不能读它的内容
    outside.write_text("secret\n", encoding="utf-8")

    def change(r):
        try:
            os.symlink(outside, r / "link")
        except OSError as e:  # Windows 未开开发者模式时不能建符号链接
            pytest.skip(f"无法创建符号链接：{e}")

    tid = _approve(dbp, gitops, repo, change)
    files = json.loads(_task(dbp, tid)["approve_manifest"])["files"]
    assert files["link"] != git(repo, "hash-object", str(outside)).strip()
    commit_all(repo, "T-001")
    assert git(repo, "ls-files", "-s", "link").startswith("120000")  # git add 存的是链接
    assert files["link"] == git(repo, "rev-parse", "HEAD:link").strip()
    assert nx.mark_done(dbp, gitops, tid)["status"] == "done"
    assert _last(dbp, tid) == ("done", "已核对")


def test_symlink_branch_without_privilege(gitops, repo, monkeypatch):
    """不需要建链接权限：用测试替身把 link 当成符号链接，确认不读目标内容、按链接文本算 blob。"""
    (repo / "link").write_text("REAL CONTENT\n", encoding="utf-8")  # 若被当作普通文件读，哈希会是这段内容的
    (repo / "same.txt").write_bytes(b"../outside.txt")  # 内容等于链接文本的普通文件：blob 哈希应相同
    monkeypatch.setattr(integrity.Path, "is_symlink", lambda self: self.name == "link")
    monkeypatch.setattr(integrity.os, "readlink", lambda p: "..\\outside.txt" if os.name == "nt" else "../outside.txt")
    got = integrity._hashes(gitops, ["link", "same.txt"], gitops.head())
    assert got == [git(repo, "hash-object", "same.txt").strip()] * 2
    monkeypatch.setattr(integrity.os, "readlink", lambda p: (_ for _ in ()).throw(OSError("x")))
    assert integrity._hashes(gitops, ["link"], gitops.head()) == [integrity.UNREADABLE]


def test_workspace_changed_while_building_manifest_is_tamper(dbp, gitops, repo, monkeypatch):
    tid = nx.create_task(dbp, "加功能", "规格")
    nx.claim(dbp, gitops, "codex", tid)
    _edit(repo)
    nx.submit(dbp, gitops, "codex", tid, "改好了")
    nx.claim(dbp, gitops, "claude", tid)
    real, calls = gitops.fingerprint, []

    def fake():  # 第一次与 review_fp 一致，生成清单之后的第二次不一致
        calls.append(1)
        return real() if len(calls) == 1 else "changed"

    monkeypatch.setattr(gitops, "fingerprint", fake)
    with pytest.raises(NexusError, match="指纹"):
        nx.submit(dbp, gitops, "claude", tid, "通过", verdict="pass")
    assert len(calls) == 2
    t = _task(dbp, tid)
    assert (t["status"], t["owner"], t["approve_manifest"]) == ("reviewing", "claude", None)
    assert _last(dbp, tid) == ("tamper", "verdict=pass")


def test_unreadable_and_payload_limit(dbp, gitops, repo):
    def change(r):  # 未跟踪的嵌套仓库：ls-files 列出目录，hash-object 算不了 → unreadable
        (r / "sub").mkdir()
        git(r / "sub", "init", "-q")
        (r / "sub" / "f.txt").write_text("x", encoding="utf-8")

    tid = _approve(dbp, gitops, repo, change)
    files = json.loads(_task(dbp, tid)["approve_manifest"])["files"]
    assert integrity.UNREADABLE in files.values()
    exc = integrity.Mismatch("x", [{"path": str(i), "reason": "r"} for i in range(60)])
    assert (len(exc.payload()["mismatch"]), exc.payload()["more"]) == (50, 10)


def test_probe_error_marks_only_that_file_unreadable(dbp, gitops, repo, monkeypatch):
    """is_symlink()/is_file() 对单个文件抛 OSError（如 PermissionError）：只把这个文件记为 unreadable，T6 照常通过。"""
    real_link, real_file = integrity.Path.is_symlink, integrity.Path.is_file

    def boom(real):
        def probe(self):
            if self.name == "new.txt":
                raise PermissionError("denied")
            return real(self)
        return probe

    monkeypatch.setattr(integrity.Path, "is_symlink", boom(real_link))
    tid = _approve(dbp, gitops, repo, _edit)
    files = json.loads(_task(dbp, tid)["approve_manifest"])["files"]
    assert files["new.txt"] == integrity.UNREADABLE
    assert files["app.py"] == git(repo, "hash-object", "app.py").strip()
    monkeypatch.setattr(integrity.Path, "is_symlink", real_link)
    monkeypatch.setattr(integrity.Path, "is_file", boom(real_file))
    assert integrity._hashes(gitops, ["app.py", "new.txt"], gitops.head()) == [files["app.py"], integrity.UNREADABLE]


def test_probe_error_retried_once_then_hashed(dbp, gitops, repo, monkeypatch):
    """is_symlink() 对 new.txt 第一次抛 OSError、第二次正常：同路径重试成功，按正常文件记哈希，其余文件不受影响。"""
    real, calls = integrity.Path.is_symlink, []

    def flaky(self):
        if self.name == "new.txt":
            calls.append(self.name)
            if len(calls) == 1:
                raise PermissionError("busy")
        return real(self)

    kind = integrity._kind

    def flaky_kind(path):  # 只在生成清单时出错；算指纹也会判断是不是链接（T-118），不算在内
        with monkeypatch.context() as m:
            m.setattr(integrity.Path, "is_symlink", flaky)
            return kind(path)

    monkeypatch.setattr(integrity, "_kind", flaky_kind)
    tid = _approve(dbp, gitops, repo, _edit)
    files = json.loads(_task(dbp, tid)["approve_manifest"])["files"]
    assert len(calls) == 2  # 第一次抛错，第二次（重试）正常
    assert files["new.txt"] == git(repo, "hash-object", "new.txt").strip()
    assert files["app.py"] == git(repo, "hash-object", "app.py").strip()
    assert integrity.UNREADABLE not in files.values()


def test_batch_oserror_falls_back_per_file(gitops, repo, monkeypatch):
    """批量 hash-object 启动失败（OSError，如命令行过长）：逐个重试；单个也失败的记为 unreadable。"""
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    (repo / "b.txt").write_text("b\n", encoding="utf-8")
    real, calls, head = gitops._run, [], gitops.head()

    def fake(*args):
        calls.append(args)
        paths = args[2:] if args[:2] == ("hash-object", "--") else ()
        if len(paths) > 1 or "b.txt" in paths:
            raise OSError("[WinError 206] 文件名或扩展名太长")
        return real(*args)

    monkeypatch.setattr(gitops, "_run", fake)
    got = integrity._hashes(gitops, ["a.txt", "b.txt"], head)
    monkeypatch.undo()
    assert got == [git(repo, "hash-object", "a.txt").strip(), integrity.UNREADABLE]
    assert [c[2:] for c in calls] == [("a.txt", "b.txt"), ("a.txt",), ("b.txt",)]
