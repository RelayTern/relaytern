"""T-034：看板一键「提交并完成」（真实的临时 git 仓库）。"""

import os
import sqlite3
import subprocess
from pathlib import Path

import pytest

from nexus import commit, config, exe, integrity, web
from nexus import db as nx
from nexus.db import NexusError

from .conftest import board, commit_all, git

MSG = "feat: 加功能 (T-001)"


def _approve(dbp, g, repo, change, tid=None) -> int:
    """codex 实现（change 修改工作区）→ claude 评审通过 → approve（同时渲染 .nexus/tasks/T-001.md）。"""
    tid = tid or nx.create_task(dbp, "加功能", "规格")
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


def _head(repo) -> str:
    return git(repo, "rev-parse", "HEAD").strip()


def _staged(repo) -> str:
    return git(repo, "diff", "--cached", "--name-only", "-z")


def _changed(repo, rev="HEAD") -> dict[str, str]:
    """提交 rev 相对父提交的 {路径: 状态字母}。"""
    parts = [p for p in git(repo, "-c", "core.quotepath=false", "show", "--name-status", "-z", "--no-renames",
                            "--format=", rev).split("\0") if p.strip()]
    return {path: st.strip() for st, path in zip(parts[0::2], parts[1::2])}


@pytest.fixture
def client(dbp, repo):
    cfg = config.Config(project=repo, db=dbp, agent=None, stale_min=45, web_port=8765)
    with board(web.create_app(cfg)) as c:
        yield c


def _post(client, tid, message=MSG, tests=True):
    return client.post(f"/api/tasks/{tid}/commit", json={"message": message, "tests_confirmed": tests})


def _refused(client, dbp, repo, tid, reason, *, staged="", **kw):
    """前置检查不通过：400 + 对应原因；没有新提交，暂存区不变（默认为空），任务状态不变。"""
    head, status = _head(repo), _task(dbp, tid)["status"]
    r = _post(client, tid, **kw)
    assert r.status_code == 400, r.text
    assert reason in r.json()["error"] and "没有执行任何写操作" in r.json()["error"]
    assert (_head(repo), _staged(repo), _task(dbp, tid)["status"]) == (head, staged, status)
    return r.json()["error"]


# ---------- 1–3 正常流程 ----------

def test_normal_flow(client, dbp, gitops, repo):
    tid = _approve(dbp, gitops, repo, _edit)
    old = _head(repo)
    p = client.get(f"/api/tasks/{tid}/commit-preview").json()
    assert p["problems"] == [] and p["message"] == MSG and p["task_md"] is True
    assert p["files"] == [{"path": "app.py", "status": "修改"}, {"path": "new.txt", "status": "新增"}]
    r = _post(client, tid, message=f"  {p['message']}\n\n正文第二行  \n")
    assert r.status_code == 200, r.text
    new = r.json()["commit"]
    assert new == _head(repo) != old
    assert git(repo, "rev-list", "--parents", "-n", "1", new).split()[1:] == [old]
    assert _changed(repo) == {"app.py": "M", "new.txt": "A", ".nexus/tasks/T-001.md": "A"}
    assert git(repo, "log", "-1", "--format=%B").strip() == f"{MSG}\n\n正文第二行"
    t = r.json()["task"]
    assert (t["status"], t["done_commit"]) == ("done", new) == (_task(dbp, tid)["status"], _task(dbp, tid)["done_commit"])
    assert _last(dbp, tid) == ("done", "已核对")
    assert _staged(repo) == "" and not gitops.dirty()


def test_deleted_file_recorded_as_deletion(client, dbp, gitops, repo):
    tid = _approve(dbp, gitops, repo, lambda r: (r / "app.py").unlink())
    assert client.get(f"/api/tasks/{tid}/commit-preview").json()["files"] == [{"path": "app.py", "status": "删除"}]
    r = _post(client, tid)
    assert r.status_code == 200, r.text
    assert _changed(repo) == {"app.py": "D", ".nexus/tasks/T-001.md": "A"}
    assert _last(dbp, tid) == ("done", "已核对")


def test_special_characters_taken_literally(client, dbp, gitops, repo):
    (repo / "a.txt").write_bytes(b"a\n")  # 如果 [ab].txt 被当成通配，会匹配到它
    commit_all(repo, "decoy")
    names = ["dir with space/中文 文件.txt", "[ab].txt", "x[1]y.txt"] + (["star*q?.txt"] if os.name != "nt" else [])

    def change(r):
        for i, n in enumerate(names):
            (r / n).parent.mkdir(parents=True, exist_ok=True)
            (r / n).write_bytes(f"{i}\n".encode())

    tid = _approve(dbp, gitops, repo, change)
    r = _post(client, tid)
    assert r.status_code == 200, r.text
    assert _changed(repo) == {**{n: "A" for n in names}, ".nexus/tasks/T-001.md": "A"}
    assert git(repo, "show", "HEAD:[ab].txt") == "1\n" and git(repo, "show", "HEAD:a.txt") == "a\n"
    assert _last(dbp, tid) == ("done", "已核对")


# ---------- 4 前置检查 1–8 ----------

def test_check1_not_approve(client, dbp, repo):
    tid = nx.create_task(dbp, "加功能", "规格")
    _refused(client, dbp, repo, tid, "不是待人工确认")


def test_check1_no_manifest(client, dbp, gitops, repo):
    tid = _approve(dbp, gitops, repo, _edit)
    with sqlite3.connect(dbp) as conn:
        conn.execute("UPDATE tasks SET approve_manifest=NULL WHERE id=?", (tid,))
    conn.close()
    _refused(client, dbp, repo, tid, "没有记录改动清单")


def test_check2_head_moved(client, dbp, gitops, repo):
    tid = _approve(dbp, gitops, repo, _edit)
    (repo / "other.txt").write_text("o\n", encoding="utf-8")
    git(repo, "add", "other.txt")
    git(repo, "commit", "-q", "--no-verify", "-m", "unrelated")
    err = _refused(client, dbp, repo, tid, "不等于评审通过时的")
    assert "不完全相同" not in err  # 改动本身没变，只有 HEAD 这一项不通过


def test_check3_content_changed(client, dbp, gitops, repo):
    tid = _approve(dbp, gitops, repo, _edit)
    (repo / "app.py").write_text("print('sneaky')\n", encoding="utf-8")
    err = _refused(client, dbp, repo, tid, "不完全相同")
    assert "app.py" in err


@pytest.mark.parametrize("rel", [".github/workflows/ci.yml", ".pre-commit-config.yaml", "sub/.pre-commit-config.yaml",
                                 "AGENTS.md", "agents.md", "secret/key.txt"])
def test_check4_protected(client, dbp, gitops, repo, rel):
    (repo / ".nexus").mkdir(exist_ok=True)  # auto.toml 有 protected 但模板不全（load_settings 失败）：仍然用它追加的路径
    (repo / ".nexus" / "auto.toml").write_text('[auto]\nprotected = ["secret/"]\n', encoding="utf-8")
    commit_all(repo, "protected")
    (repo / ".nexus" / "auto.toml").write_text("[auto]\nprotected = []\n", encoding="utf-8")  # 工作区里去掉、没提交：不采用（T-099）

    def change(r):
        (r / rel).parent.mkdir(parents=True, exist_ok=True)
        (r / rel).write_text("x\n", encoding="utf-8")

    tid = _approve(dbp, gitops, repo, change)
    assert rel in _refused(client, dbp, repo, tid, "受保护路径")


@pytest.mark.parametrize("name, text", [
    ("auto.toml", "这不是 toml [[["), ("auto.toml", '[auto]\nprotected = "secret/"\n'), ("auto.toml", "auto = 3\n"),
    ("flow.toml", '[flow]\nmode = "team"\n'), ("flow.toml", '[flow]\nworktree = true\ntarget = "elsewhere"\n')])
def test_check4_base_only_when_committed_rules_are_bad(client, dbp, gitops, repo, name, text):
    """已提交的配置读不了时（包括启用了任务目录、主目录却不在目标分支上），仍检查写死的受保护路径，也不退回去读工作区里改好的版本（T-099）。"""
    tid = nx.create_task(dbp, "加功能", "规格")
    nx.claim(dbp, gitops, "codex", tid)  # 之前就开始做的任务：flow.toml 不合格时，新任务不能领取（T-107）
    nx.handoff(dbp, gitops, "codex", tid, "先停一下")
    (repo / ".nexus").mkdir(exist_ok=True)
    (repo / ".nexus" / name).write_text(text, encoding="utf-8")
    commit_all(repo, "bad rules")
    (repo / ".nexus" / name).write_text('[auto]\nprotected = ["secret/"]\n' if name == "auto.toml" else "", encoding="utf-8")
    protected = commit._protected(gitops)
    assert protected == commit.BASE
    assert commit._blocked("CLAUDE.md", protected) and not commit._blocked("nexus/x.py", commit.BASE)
    _approve(dbp, gitops, repo, lambda r: (r / "CLAUDE.md").write_text("x\n", encoding="utf-8"), tid)
    assert "CLAUDE.md" in _refused(client, dbp, repo, tid, "受保护路径")


def test_check5_unreadable(client, dbp, gitops, repo):
    def change(r):  # 未跟踪的嵌套仓库：hash-object 算不了 → unreadable
        (r / "sub").mkdir()
        git(r / "sub", "init", "-q")
        (r / "sub" / "f.txt").write_text("x", encoding="utf-8")

    tid = _approve(dbp, gitops, repo, change)
    _refused(client, dbp, repo, tid, "无法读取")


def test_check6_index_not_empty(client, dbp, gitops, repo):
    tid = _approve(dbp, gitops, repo, _edit)
    git(repo, "add", "app.py")
    staged = _staged(repo)
    assert staged
    _refused(client, dbp, repo, tid, "暂存区已经有内容", staged=staged)  # 原有暂存内容保持不变


@pytest.mark.parametrize("tests", [False, "true", 1, None])
def test_check7_tests_not_confirmed(client, dbp, gitops, repo, tests):
    tid = _approve(dbp, gitops, repo, _edit)
    _refused(client, dbp, repo, tid, "我已跑过全量测试", tests=tests)


@pytest.mark.parametrize("message", ["", "  \n\t ", "x" * 2001, 123])
def test_check8_message(client, dbp, gitops, repo, message):
    tid = _approve(dbp, gitops, repo, _edit)
    _refused(client, dbp, repo, tid, "提交说明", message=message)


def test_message_at_limit_ok(client, dbp, gitops, repo):
    tid = _approve(dbp, gitops, repo, _edit)
    assert _post(client, tid, message=" " + "字" * 2000 + " ").status_code == 200


def _no_writes(monkeypatch) -> list:
    writes: list = []
    monkeypatch.setattr(commit, "_git", lambda *a, **k: writes.append(a))
    return writes


def test_check2_regenerated_manifest_head_differs(client, dbp, gitops, repo, monkeypatch):
    """首次读到的 HEAD 等于清单 head（A），重新生成的清单 head 却是 B、文件表相同 → add 之前就 400，没有任何写调用。"""
    tid = _approve(dbp, gitops, repo, _edit)
    real, other = integrity.manifest, "b" * 40
    monkeypatch.setattr(commit.integrity, "manifest", lambda g: {**real(g), "head": other})
    writes = _no_writes(monkeypatch)
    err = _refused(client, dbp, repo, tid, "不等于评审通过时的")
    assert other[:12] in err and "不完全相同" not in err and writes == []


def test_check8_message_not_utf8(client, dbp, gitops, repo, monkeypatch):
    """单独的高代理码位：非空、长度都通过，但编码成 UTF-8 失败 → 400，没有调用 add。"""
    tid = _approve(dbp, gitops, repo, _edit)
    writes = _no_writes(monkeypatch)
    head = _head(repo)
    r = client.post(f"/api/tasks/{tid}/commit", content=b'{"message": "feat \\ud800 x", "tests_confirmed": true}',
                    headers={"Content-Type": "application/json"})
    assert r.status_code == 400, r.text
    assert "UTF-8" in r.json()["error"] and "没有执行任何写操作" in r.json()["error"] and writes == []
    assert (_head(repo), _staged(repo), _task(dbp, tid)["status"]) == (head, "", "approve")


def test_task_md_ignored_refused(client, dbp, gitops, repo):
    """任务文档存在但被 .gitignore 忽略：task_md 仍为 true，problems 提示人工提交，不强制添加。"""
    (repo / ".gitignore").write_text("ignored.log\n.nexus/tasks/\n", encoding="utf-8")
    commit_all(repo, "ignore task docs")
    tid = _approve(dbp, gitops, repo, _edit)
    assert (repo / ".nexus" / "tasks" / "T-001.md").is_file()
    p = client.get(f"/api/tasks/{tid}/commit-preview").json()
    assert p["task_md"] is True and p["problems"] == ["任务文档被 .gitignore 忽略，请人工提交"]
    _refused(client, dbp, repo, tid, "任务文档被 .gitignore 忽略，请人工提交")


# ---------- 5–7 ----------

def test_unrelated_untracked_file_refused(client, dbp, gitops, repo):
    tid = _approve(dbp, gitops, repo, _edit)
    (repo / "stray.txt").write_text("not mine\n", encoding="utf-8")
    assert "stray.txt" in _refused(client, dbp, repo, tid, "不完全相同")
    assert (repo / "stray.txt").read_text(encoding="utf-8") == "not mine\n"
    assert "stray.txt" in gitops.untracked()


def _hook(repo, body: str) -> None:
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.parent.mkdir(parents=True, exist_ok=True)
    hook.write_text("#!/bin/sh\n" + body, encoding="utf-8", newline="\n")
    os.chmod(hook, 0o755)


@pytest.mark.host  # 要让 git 真的运行钩子，沙箱里启动不了 sh
def test_hook_failure_restores_index(client, dbp, gitops, repo):
    tid = _approve(dbp, gitops, repo, _edit)
    _hook(repo, "echo HOOK-SAYS-NO\necho HOOK-STDERR >&2\nexit 1\n")
    head, before = _head(repo), (repo / "app.py").read_bytes()
    r = _post(client, tid)
    assert r.status_code == 400
    err = r.json()["error"]
    assert "HOOK-SAYS-NO" in err and "HOOK-STDERR" in err and "已撤回暂存区" in err
    assert (_head(repo), _staged(repo), _task(dbp, tid)["status"]) == (head, "", "approve")
    assert (repo / "app.py").read_bytes() == before and (repo / "new.txt").exists()
    assert "new.txt" in gitops.untracked()  # 新文件回到未跟踪，工作区不变


def test_timeout_keeps_captured_output(dbp, gitops, repo, monkeypatch):
    """commit 超时：超时说明后附上已捕获输出的最后 2000 字；暂存区撤回，HEAD 和任务状态不变。"""
    tid = _approve(dbp, gitops, repo, _edit)
    real = commit.subprocess.run

    def fake(argv, **kw):
        if argv[3:5] == ["commit", "-F"]:
            raise subprocess.TimeoutExpired(argv, kw["timeout"], output=b"A" * 5000 + b"HOOK-OUT", stderr=b"HOOK-ERR")
        return real(argv, **kw)

    monkeypatch.setattr(commit.subprocess, "run", fake)
    head = _head(repo)
    with pytest.raises(NexusError) as ei:
        commit.commit(dbp, gitops, tid, MSG, True)
    err = str(ei.value)
    assert "超过 180 秒未完成" in err and "HOOK-OUT" in err and "HOOK-ERR" in err and "已撤回暂存区" in err
    assert "A" * 2001 not in err
    assert (_head(repo), _staged(repo), _task(dbp, tid)["status"]) == (head, "", "approve")


def test_only_the_three_write_commands(dbp, gitops, repo, monkeypatch):
    """成功时只有 add 和 commit；失败时再加一条 reset（同一批路径）。全部带列表参数、--literal-pathspecs。"""
    calls, real = [], commit.subprocess.run

    def spy(argv, **kw):  # subprocess 是同一个模块：只记 commit._git 发出的调用（只读的 Git._run 超时都是 30 秒）
        if kw.get("timeout") != 30:
            assert argv[:3] == [exe.git(repo), "-c", "core.quotepath=false"] and "shell" not in kw
            calls.append((argv[3:], kw.get("stdin"), kw.get("input"), kw["timeout"], kw["env"]["GIT_TERMINAL_PROMPT"]))
        return real(argv, **kw)

    monkeypatch.setattr(commit.subprocess, "run", spy)
    tid = _approve(dbp, gitops, repo, _edit)
    _hook(repo, "exit 1\n")
    paths = ["app.py", "new.txt", ".nexus/tasks/T-001.md"]
    dn = commit.subprocess.DEVNULL
    with pytest.raises(NexusError):
        commit.commit(dbp, gitops, tid, MSG, True)
    assert calls == [(["--literal-pathspecs", "add", "--all", "--", *paths], dn, None, 60, "0"),
                     (["commit", "-F", "-"], None, (MSG + "\n").encode(), 180, "0"),
                     (["--literal-pathspecs", "reset", "-q", "--", *paths], dn, None, 60, "0")]
    calls.clear()
    (repo / ".git" / "hooks" / "pre-commit").unlink()
    commit.commit(dbp, gitops, tid, MSG, True)
    assert [c[0][:2] for c in calls] == [["--literal-pathspecs", "add"], ["commit", "-F"]]


@pytest.mark.host  # 要让 git 真的运行钩子，沙箱里启动不了 sh
def test_hook_sneaks_extra_file_gives_409_and_keeps_commit(client, dbp, gitops, repo):
    tid = _approve(dbp, gitops, repo, _edit)
    _hook(repo, "echo sneaky > extra.txt\ngit add extra.txt\n")
    old = _head(repo)
    r = _post(client, tid)
    assert r.status_code == 409
    assert {"path": "extra.txt", "reason": integrity.EXTRA} in r.json()["mismatch"]
    assert _head(repo) != old and "extra.txt" in _changed(repo)  # 提交保留，不回滚
    assert _task(dbp, tid)["status"] == "approve"


def test_preview_has_no_side_effects(client, dbp, gitops, repo):
    tid = _approve(dbp, gitops, repo, _edit)
    snap = lambda: (git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all"), _staged(repo),
                    git(repo, "ls-files", "-s"), _head(repo), _task(dbp, tid)["status"])
    before = snap()
    r = client.get(f"/api/tasks/{tid}/commit-preview")
    assert r.status_code == 200 and r.json()["problems"] == []
    assert snap() == before
    (repo / "stray.txt").write_text("x", encoding="utf-8")  # 有问题时 problems 逐条列出，同样没有副作用
    before = snap()
    assert any("不完全相同" in p for p in client.get(f"/api/tasks/{tid}/commit-preview").json()["problems"])
    assert snap() == before


# ---------- 8 接口、锁、静态断言 ----------

def test_api_guard_rejects_missing_origin(client, dbp, gitops, repo):
    tid = _approve(dbp, gitops, repo, _edit)
    head = _head(repo)
    r = client.post(f"/api/tasks/{tid}/commit", json={"message": MSG, "tests_confirmed": True}, headers={"Origin": ""})
    assert r.status_code == 403 and "Origin" in r.json()["error"]
    assert client.get(f"/api/tasks/{tid}/commit-preview", headers={"Host": "evil.example"}).status_code == 403
    assert (_head(repo), _staged(repo), _task(dbp, tid)["status"]) == (head, "", "approve")
    assert client.get(f"/api/tasks/{tid}/commit-preview").status_code == 200


def test_concurrent_commit_refused(dbp, gitops, repo):
    tid = _approve(dbp, gitops, repo, _edit)
    assert commit._lock.acquire(blocking=False)
    try:
        with pytest.raises(NexusError, match="另一个提交"):
            commit.commit(dbp, gitops, tid, MSG, True)
    finally:
        commit._lock.release()
    assert commit.commit(dbp, gitops, tid, MSG, True)["task"]["status"] == "done"


def test_source_has_no_push_or_no_verify():
    src = Path(commit.__file__).read_text(encoding="utf-8")
    assert "push" not in src and "--no-verify" not in src
