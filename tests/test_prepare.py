"""T-107：.nexus/flow.toml 启用任务目录（worktree = true）和看板的「准备工作目录」。仓库和任务目录都在 tmp_path 里。

flow.toml 的校验和规则来源在 test_flow.py，建立目录本身在 test_worktree.py。"""

import asyncio
import subprocess
from contextlib import AsyncExitStack
from pathlib import Path

import pytest

from nexus import config, flow, web, worktree
from nexus import db as nx
from nexus.db import NexusError
from nexus.gitops import Git

from .conftest import board, commit_all, git
from .test_auto import calls, fake_clis, make, project, status, to_review  # noqa: F401
from .test_mcp_tools import _call, _call_err, _open
from .test_worktree import state

ON, OFF = "[flow]\nworktree = true\n", "[flow]\nworktree = false\n"


def put_flow(repo: Path, text: str, commit: bool = True) -> None:
    """改 .nexus/flow.toml；只提交这一个文件，工作区里别的改动不动。"""
    path = repo / flow.FLOW
    path.parent.mkdir(exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    if commit:
        git(repo, "add", "--", flow.FLOW)
        git(repo, "commit", "-q", "--no-verify", "-m", "flow", "--", flow.FLOW)


@pytest.fixture
def main(repo) -> Path:
    """主目录在 main 分支上，启用了任务目录，工作区干净。"""
    git(repo, "branch", "-M", "main")
    put_flow(repo, ON)
    return repo


@pytest.fixture
def g(main) -> Git:
    return Git(main)


@pytest.fixture
def tid(dbp) -> int:
    return nx.create_task(dbp, "任务", "规格")


def connect(repo: Path, dbp: Path):
    return board(web.create_app(config.Config(project=repo, db=dbp, agent=None, stale_min=45, web_port=8765)))


@pytest.fixture
def client(main, dbp):
    with connect(main, dbp) as c:
        yield c


def dump(dbp: Path, tid: int) -> dict:
    return nx.task_detail(dbp, tid)


def edit(repo: Path) -> None:
    (repo / "app.py").write_text("print('hi')\n", encoding="utf-8")


# ---------- 启用后：先准备，再领取 ----------


def test_prepare_then_claim(main, g, dbp, tid, client):
    before, was, head = state(main), dump(dbp, tid), git(main, "rev-parse", "HEAD").strip()
    path = main.with_name("repo-wt") / "T-001"

    async def go():
        async with AsyncExitStack() as stack:
            codex = await _open(stack, "codex", main, dbp)
            error = await _call_err(codex, "claim_task", task_id="T-001")  # 没准备：拒绝，什么都不变，也不自己建目录
            assert "项目=repo 身份=codex T-001 还没有工作目录，不能领取" in error and "看板的任务卡上点「准备工作目录」" in error
            assert dump(dbp, tid) == was and state(main) == before and not path.parent.exists()

            s = client.get("/api/state").json()
            assert s["flow"] == {"worktree": True, "target": "main", "problem": ""} and s["tasks"][0]["prepare"] is True
            r = client.post("/api/tasks/T-001/prepare")
            assert r.status_code == 200, r.text
            assert r.json() == worktree.record(dbp, tid) and (r.json()["worktree"], r.json()["branch"]) == (str(path), "task/T-001")
            assert (r.json()["target"], r.json()["sync_commit"]) == ("main", head) and dump(dbp, tid) == was
            assert git(path, "symbolic-ref", "HEAD").strip() == "refs/heads/task/T-001" and git(path, "rev-parse", "HEAD").strip() == head
            assert client.get("/api/state").json()["tasks"][0]["prepare"] is False

            assert f"## 工作目录：{path.as_posix()}\n" in await _call(codex, "claim_task", task_id="T-001")

    asyncio.run(asyncio.wait_for(go(), timeout=60))
    assert dump(dbp, tid)["task"]["status"] == "doing"
    assert {k: state(main)[k] for k in ("status", "files", "head")} == {k: before[k] for k in ("status", "files", "head")}


def test_request_values_ignored(main, dbp, tid, client, tmp_path):
    git(main, "branch", "other")
    r = client.post("/api/tasks/1/prepare", json={
        "path": str(tmp_path / "evil"), "worktree": str(tmp_path / "evil"), "branch": "other", "target": "other", "commit": "HEAD~1", "sync_commit": "HEAD~1"})
    assert r.status_code == 200 and not (tmp_path / "evil").exists()
    row = worktree.record(dbp, tid)
    assert row["worktree"] == str(main.with_name("repo-wt") / "T-001") and (row["branch"], row["target"]) == ("task/T-001", "main")
    assert row["sync_commit"] == git(main, "rev-parse", "main").strip()


def test_claim_refused_before_looking_at_main_dir(main, g, dbp, tid):
    """主目录有没提交的改动也照样提示去准备，不让人去清理主目录；有别的在途任务时先说在途任务。"""
    edit(main)
    with pytest.raises(NexusError, match="还没有工作目录，不能领取"):
        nx.claim(dbp, g, "codex", tid)
    assert worktree.prepare(dbp, g, tid)["branch"] == "task/T-001"  # 主目录的改动也不挡准备
    nx.claim(dbp, g, "codex", tid)
    with pytest.raises(NexusError, match="已有在途任务 T-001"):
        nx.claim(dbp, g, "codex", nx.create_task(dbp, "下一个", "规格"))


# ---------- 不能准备：都不建目录，任务状态不变 ----------


def disabled(main, g, dbp, tid):
    put_flow(main, OFF)


def no_file(main, g, dbp, tid):
    git(main, "rm", "-q", "--", flow.FLOW)
    git(main, "commit", "-q", "--no-verify", "-m", "remove flow")


def uncommitted(main, g, dbp, tid):  # 工作区里启用了但没提交：不算
    put_flow(main, OFF)
    put_flow(main, ON, commit=False)


def claimed(main, g, dbp, tid):  # 启用前领取过又交还，没有留下改动
    put_flow(main, OFF)
    nx.claim(dbp, g, "codex", tid)
    nx.handoff(dbp, g, "codex", tid, "换人")
    put_flow(main, ON)


def leftover(main, g, dbp, tid):
    put_flow(main, OFF)
    nx.claim(dbp, g, "codex", tid)
    edit(main)
    nx.handoff(dbp, g, "codex", tid, "做到一半")
    put_flow(main, ON)


def only_wip(main, g, dbp, tid):  # 正常流程里不会单独出现，条件仍然各自成立
    with nx._tx(dbp) as conn:
        conn.execute("UPDATE tasks SET has_wip=1 WHERE id=?", (tid,))


def doing(main, g, dbp, tid):
    put_flow(main, OFF)
    nx.claim(dbp, g, "codex", tid)
    put_flow(main, ON)


def blocked(main, g, dbp, tid):
    nx.block(dbp, g, tid, "先等等")


def elsewhere(main, g, dbp, tid):
    git(main, "checkout", "-q", "-b", "other")


def bad_file(main, g, dbp, tid):
    put_flow(main, '[flow]\nworktree = true\nmode = "team"\n')


def taken_branch(main, g, dbp, tid):
    git(main, "branch", "task/T-001")


def failing(main, g, dbp, tid):
    """检出到一半失败。"""
    (main / ".gitattributes").write_text("*.py filter=broken\n", encoding="utf-8")
    commit_all(main, "attrs")
    git(main, "config", "filter.broken.smudge", "exit 1")
    git(main, "config", "filter.broken.required", "true")


# 做法 → (原因, 看板的 prepare)：最后两种要真的去建才知道
REFUSED = {disabled: ("没有启用任务目录", False), no_file: ("没有启用任务目录", False), uncommitted: ("没有启用任务目录", False),
           claimed: ("现在是 todo，已经领取过）", False), leftover: ("现在是 todo，已经领取过，有遗留改动）", False), only_wip: ("现在是 todo，有遗留改动）", False),
           doing: ("现在是 doing，已经领取过）", False), blocked: ("现在是 blocked）", False),
           elsewhere: ("在分支 other 上，不在目标分支 main 上", False), bad_file: ("还没有实现", False),
           taken_branch: ("分支 task/T-001 已经存在", True), failing: ("没有建成", True)}


@pytest.mark.parametrize("how", REFUSED, ids=lambda f: f.__name__)
def test_prepare_refused(main, g, dbp, tid, client, how):
    how(main, g, dbp, tid)
    why, can = REFUSED[how]
    before, was = state(main), dump(dbp, tid)
    assert client.get("/api/state").json()["tasks"][0]["prepare"] is can
    r = client.post("/api/tasks/T-001/prepare")
    assert r.status_code == 400 and why in r.json()["error"], r.text
    root = main.with_name("repo-wt")
    assert state(main) == before and dump(dbp, tid) == was and worktree.record(dbp, tid) is None and not (root.exists() and any(root.iterdir()))


def test_prepare_twice_refused(main, dbp, tid, client):
    assert client.post("/api/tasks/T-001/prepare").status_code == 200
    before, was, row = state(main), dump(dbp, tid), worktree.record(dbp, tid)
    r = client.post("/api/tasks/T-001/prepare")
    assert r.status_code == 400 and "已经有独立目录的记录" in r.json()["error"]
    assert state(main) == before and dump(dbp, tid) == was and worktree.record(dbp, tid) == row


def test_task_blocked_while_preparing(main, g, dbp, tid, monkeypatch):
    """检查过之后、写记录之前任务变了：写记录的事务里再查一次，不建目录。"""
    real = flow.target_commit

    def late(repo, target):
        if nx.task_detail(dbp, tid)["task"]["status"] == "todo" and isinstance(repo, worktree.Repo):
            nx.block(dbp, g, tid)
        return real(repo, target)

    monkeypatch.setattr(flow, "target_commit", late)
    with pytest.raises(NexusError, match="现在是 blocked"):
        worktree.prepare(dbp, g, tid)
    assert worktree.record(dbp, tid) is None and not main.with_name("repo-wt").exists() and git(main, "branch", "--list", "task/*") == ""


def test_unblocked_new_task_can_be_prepared(g, dbp, tid):
    """阻塞过、但从没被领取过的任务，解除以后照样可以准备。"""
    nx.block(dbp, g, tid)
    nx.unblock(dbp, tid)
    assert worktree.prepare(dbp, g, tid)["task_id"] == tid


def test_unknown_task(client):
    assert "不存在" in client.post("/api/tasks/9/prepare").json()["error"]


@pytest.mark.parametrize("how, why", [(elsewhere, "还没有工作目录"), (bad_file, "还没有实现")], ids=["elsewhere", "bad-file"])
def test_new_task_never_claimed_in_main_dir(main, g, dbp, tid, how, why):
    """启用后主目录切走了，或者 flow.toml 改坏了：新任务也不会退回主目录里做。"""
    how(main, g, dbp, tid)
    before, was = state(main), dump(dbp, tid)
    with pytest.raises(NexusError, match=why):
        nx.claim(dbp, g, "codex", tid)
    assert state(main) == before and dump(dbp, tid) == was


# ---------- 启用前就开始的任务：仍在主目录 ----------


def test_started_task_stays_in_main_dir(main, g, dbp, tid):
    """启用前交还过的任务：再领取、评审不通过、返工、再评审都在主目录。"""
    claimed(main, g, dbp, tid)
    for agent, verdict in (("codex", "fail"), ("codex", "pass")):
        got = nx.claim(dbp, g, agent, tid)
        assert (got["role"], "workdir" in got, "工作目录" in got["packet"]) == ("implementer", False, False)
        edit(main)
        assert nx.submit(dbp, g, agent, tid, "做完")["has_wip"] == 1
        got = nx.claim(dbp, g, "claude", tid)
        assert (got["role"], "workdir" in got) == ("reviewer", False) and "+print('hi')" in got["packet"]
        nx.submit(dbp, g, "claude", tid, "结论", verdict, "缺注释")
    assert dump(dbp, tid)["task"]["status"] == "approve" and (main / ".nexus" / "tasks" / "T-001.md").is_file()
    assert worktree.record(dbp, tid) is None and not main.with_name("repo-wt").exists()


def test_scheduler_keeps_started_task_in_main_dir(make, project, dbp, tmp_path, monkeypatch):  # noqa: F811
    """自动流转：启用前已经提交评审的任务，启用后的自动评审和返工都在主目录里调起。"""
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    git(project, "branch", "-M", "main")
    tid = to_review(dbp, project, "claude")
    put_flow(project, ON)
    auto = make()
    assert auto.tick() == "codex review T-001" and status(dbp, tid) == "todo"
    assert auto.tick() == "claude implement T-001" and status(dbp, tid) == "review" and auto.enabled
    assert [Path(c["cwd"]).resolve() for c in calls(tmp_path)] == [project.resolve()] * 2
    assert worktree.record(dbp, tid) is None and not project.with_name("repo-wt").exists()


# ---------- 看板状态接口 ----------


@pytest.fixture
def started(monkeypatch) -> list[list[str]]:
    """记下启动过的每个进程。"""
    seen, popen = [], subprocess.Popen

    class Spy(popen):
        def __init__(self, args, *rest, **kw):
            seen.append([str(a) for a in args])
            super().__init__(args, *rest, **kw)

    monkeypatch.setattr(subprocess, "Popen", Spy)
    return seen


@pytest.mark.parametrize("text", [None, OFF, '[flow]\ntarget = "release"\n'], ids=["no-file", "off", "target"])
def test_state_starts_no_git_when_disabled(repo, dbp, tid, started, text):
    if text:
        put_flow(repo, text)
    with connect(repo, dbp) as c:
        started.clear()
        for _ in range(3):
            s = c.get("/api/state").json()
            assert s["flow"] == {"worktree": False, "target": "release" if text and "release" in text else "main", "problem": ""}
            assert s["tasks"][0]["prepare"] is False
        assert started == []
        (repo / "x.txt").write_text("x", encoding="utf-8")  # 又有新提交：只在第一次读时问一次 git
        commit_all(repo, "x")
        c.get("/api/state")
        started.clear()
        c.get("/api/state")
        assert started == []


def test_state_follows_committed_flow_toml(main, g, dbp, tid, client):
    look = lambda: (lambda s: (s["flow"]["worktree"], s["flow"]["problem"], s["tasks"][0]["prepare"]))(client.get("/api/state").json())  # noqa: E731
    assert look() == (True, "", True)
    put_flow(main, OFF, commit=False)  # 没提交的改动不采用，和领取时看的是同一个版本
    assert look() == (True, "", True)
    put_flow(main, OFF)
    assert look() == (False, "", False)
    put_flow(main, ON)
    git(main, "checkout", "-q", "-b", "other")
    on, why, can = look()
    assert on and "不在目标分支 main 上" in why and not can
    put_flow(main, "[flow\n")
    on, why, can = look()
    assert not on and "不是合格的 TOML" in why and not can


def test_state_marks_each_task(main, g, dbp, tid, client):
    claimed(main, g, dbp, tid)
    ids = nx.create_batch(dbp, {"new": ("新任务", "规格", []), "ready": ("准备好的", "规格", []), "wait": ("等前置", "规格", ["new"])})
    worktree.prepare(dbp, g, ids["ready"])
    marks = {t["id"]: t["prepare"] for t in client.get("/api/state").json()["tasks"]}
    assert marks == {tid: False, ids["new"]: True, ids["ready"]: False, ids["wait"]: False}
