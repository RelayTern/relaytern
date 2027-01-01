"""T-113：任务做到一半时「同步规则」：任务待领取或待评审时把目标分支的新提交合进任务目录，没提交的内容留着。
和自动调起互斥的在 test_auto_sync_rules.py。仓库和任务目录都在 tmp_path 里。"""

import re
import sqlite3
import subprocess
import threading
from pathlib import Path

import pytest

from nexus import commit, config, merge, sync, web, worktree
from nexus import db as nx
from nexus.auto import scheduler
from nexus.db import NexusError
from nexus.gitops import Git

from .conftest import board, commit_all, git, with_task
from .test_auto_sync import advance  # 只提交指定的文件
from .test_merge import MSG, Crash, head, hook, last, task
from .test_sync import OTHER, final, first, g, main, new_task, write  # noqa: F401
from .test_worktree import state

RULES = {".nexus/CONFIRMED.md": "新的裁定\n", "AGENTS.md": "新的协议\n"}
NEWS = {**RULES, "later.txt": "main 新加的\n"}


@pytest.fixture
def path(main, dbp) -> Path:  # noqa: F811
    """T-001 的任务目录，任务还没开始。"""
    return with_task(main, dbp, new_task)


@pytest.fixture
def client(main, dbp):  # noqa: F811
    with board(web.create_app(config.Config(project=main, db=dbp, agent=None, stale_min=45, web_port=8765))) as c:
        yield c


def go(dbp, g) -> dict:  # noqa: F811
    return sync.rules(dbp, g, 1)


def work(dbp, g, path, files: dict, summary="做完") -> None:  # noqa: F811
    nx.claim(dbp, g, "codex", 1)
    write(path, files)
    nx.submit(dbp, g, "codex", 1, summary)


def judge(dbp, g, verdict: str) -> dict:  # noqa: F811
    got = nx.claim(dbp, g, "claude", 1)
    nx.submit(dbp, g, "claude", 1, "结论", verdict=verdict, findings="要改" if verdict == "fail" else None)
    return got


def everything(path: Path) -> dict:
    """任务目录里的每个文件（不含 .git），连同提交和暂存区。"""
    files = {p.relative_to(path).as_posix(): p.read_bytes() for p in path.rglob("*") if p.is_file() and p.name != ".git"}
    return {"files": files, "head": head(path), "index": git(path, "ls-files", "-s"), "status": git(path, "status", "--porcelain", "--ignored")}


def synced(path: Path, dbp, target: str) -> None:
    row = worktree.record(dbp, 1)
    assert (row["sync_commit"], row["ready_commit"], task(dbp)["base_commit"]) == (target, None, target)
    assert git(path, "merge-base", "HEAD", target).strip() == target and not merge._merging(Git(path))
    assert not nx.syncing(dbp, 1) and not commit._lock.locked()
    assert scheduler.protected_changes(worktree.git_for(dbp, Git(path.parent.with_name("repo")), 1), scheduler.BASE) == []


def finish(main, dbp, g) -> None:  # noqa: F811
    """评审通过以后照常提交、合并、完成。"""
    assert merge.commit_done(dbp, g, 1, MSG, True)["task"]["status"] == "done" and last(dbp) == ("done", "已核对")
    assert (main / "later.txt").read_text(encoding="utf-8") == NEWS["later.txt"]
    assert (main / "AGENTS.md").read_text(encoding="utf-8") == RULES["AGENTS.md"]


def refused(dbp, g, main, path, *words: str) -> None:  # noqa: F811
    """拒绝以后，任务目录、主目录、任务库都一个字不变，任务也没有一直占着。"""
    before = everything(path), state(main), nx.task_detail(dbp, 1), worktree.record(dbp, 1)
    with pytest.raises(NexusError) as e:
        go(dbp, g)
    assert all(w in str(e.value) for w in words), str(e.value)
    assert (everything(path), state(main), nx.task_detail(dbp, 1), worktree.record(dbp, 1)) == before
    assert not nx.syncing(dbp, 1) and not commit._lock.locked()


# ---------- 四种情况：同步后都能继续做完 ----------


def test_task_not_started(main, g, dbp, path):  # noqa: F811
    to = advance(main, NEWS)
    out = go(dbp, g)
    assert (out["done"], out["commit"], out["count"], out["rules"]) == (True, to, 1, sorted(RULES))
    assert head(path) == to and (out["task"]["status"], out["task"]["implementers"], out["task"]["has_wip"]) == ("todo", "", 0)  # 快进，没有合并提交
    synced(path, dbp, to)
    assert last(dbp)[0] == "sync_rules" and all(rel in last(dbp)[1] for rel in RULES)
    got = nx.claim(dbp, g, "codex", 1)
    assert got["task"]["base_commit"] == to and "新的协议" not in got["packet"]
    assert (path / "AGENTS.md").read_text(encoding="utf-8") == RULES["AGENTS.md"]
    write(path, {"new.txt": "新文件\n"})
    nx.submit(dbp, g, "codex", 1, "做完")
    judge(dbp, g, "pass")
    finish(main, dbp, g)


WIP = {**first("shared.txt"), "new.txt": "新文件\n", "d/a.txt": None}  # 改了的、没跟踪的、删掉的


def test_rework_with_uncommitted_changes(main, g, dbp, path):  # noqa: F811
    work(dbp, g, path, WIP)
    judge(dbp, g, "fail")
    before, to = everything(path), advance(main, NEWS)
    assert go(dbp, g)["task"]["status"] == "todo" and task(dbp)["has_wip"] == 1 and head(path) == to
    synced(path, dbp, to)
    after = everything(path)
    assert after["files"] == {**before["files"], **{k: v.encode() for k, v in NEWS.items()}}  # 没提交的一个字不变，只多了 main 带来的
    assert after["status"] == before["status"]
    packet = nx.claim(dbp, g, "codex", 1)["packet"]
    assert "任务改的" in packet and "main 新加的" not in packet and "要改" in packet
    write(path, {"new.txt": "第二轮\n"})
    nx.submit(dbp, g, "codex", 1, "第二轮")
    judge(dbp, g, "pass")
    finish(main, dbp, g)
    assert (main / "shared.txt").read_text(encoding="utf-8").startswith("任务改的\n") and not (main / "d").exists()


def test_rework_with_own_commits(main, g, dbp, path):  # noqa: F811
    """任务分支上已经有自己的提交，又有没提交的返工内容：产生合并提交，两样都在。"""
    begin = head(main)
    work(dbp, g, path, first("shared.txt"))
    judge(dbp, g, "pass")
    commit_all(path, "第一轮")
    nx.reject(dbp, 1, "再改改")
    work(dbp, g, path, {"new.txt": "第二轮\n", "app.py": "print('第二轮')\n"})
    judge(dbp, g, "fail")
    mine, before, to = head(path), everything(path), advance(main, {**NEWS, **final("shared.txt")})
    assert go(dbp, g)["task"]["status"] == "todo"
    assert git(path, "rev-list", "--parents", "-n", "1", "HEAD").split()[1:] == [mine, to] and begin != to
    assert git(path, "log", "-1", "--format=%s").strip() == f"merge: 同步 main {to[:12]} (T-001)"
    synced(path, dbp, to)
    after = everything(path)
    assert after["status"] == before["status"] and all(after["files"][f] == before["files"][f] for f in ("new.txt", "app.py"))
    packet = nx.claim(dbp, g, "codex", 1)["packet"]
    assert "任务改的" in packet and "第二轮" in packet and "main 新加的" not in packet
    nx.submit(dbp, g, "codex", 1, "第三轮")
    judge(dbp, g, "pass")
    finish(main, dbp, g)
    text = (main / "shared.txt").read_text(encoding="utf-8")
    assert text.startswith("任务改的\n") and text.endswith("main 改的\n")


def test_waiting_for_review(main, g, dbp, path):  # noqa: F811
    work(dbp, g, path, WIP)
    to = advance(main, NEWS)
    t = go(dbp, g)["task"]
    assert (t["status"], t["owner"], t["review_fp"], t["has_wip"], t["implementers"]) == ("review", None, None, 1, "codex")
    synced(path, dbp, to)
    with pytest.raises(NexusError, match="不能评审自己的任务"):
        nx.claim(dbp, g, "codex", 1)
    packet = judge(dbp, g, "pass")["packet"]
    assert f"base_commit: {to}" in packet and "任务改的" in packet and "main 新加的" not in packet
    finish(main, dbp, g)


# ---------- 改了同一个文件、冲突：什么都不改 ----------


SAME = {  # 做法 → (没提交的内容, main 的新提交, 报出来的文件)
    "都改了": (first("shared.txt"), final("shared.txt"), "shared.txt"), "都新增": ({"new.txt": "我的\n"}, {"new.txt": "main 的\n"}, "new.txt"),
    "被忽略的": ({"ignored.log": "我的日志\n"}, {"ignored.log": "main 的日志\n"}, "ignored.log"),
    "删掉的": ({"d/a.txt": None}, final("d/a.txt"), "d/a.txt"), "大小写不同": ({"new.txt": "我的\n"}, {"NEW.TXT": "main 的\n"}, "new.txt"),
    "main 删掉": (first("shared.txt"), {"shared.txt": None}, "shared.txt"),
    "规则文件": ({".nexus/CONFIRMED.md": "agent 改的\n"}, RULES, ".nexus/CONFIRMED.md")}


@pytest.mark.parametrize("own", [False, True], ids=["没有提交", "有自己的提交"])
def test_same_file_is_refused(main, g, dbp, path, own):  # noqa: F811
    """七种做法依次在同一个任务目录里试（T-116）：每次被拒绝以后什么都没变，把两边的文件恢复原样再试下一种。"""
    if own:
        work(dbp, g, path, {"one.txt": "第一轮\n"})
        commit_all(path, "第一轮")
        judge(dbp, g, "fail")
    work(dbp, g, path, {"keep.txt": "别的改动\n"})
    begin, clean = head(main), everything(path)
    for how, (mine, theirs, name) in SAME.items():
        write(path, mine)
        assert everything(path) != clean, how
        advance(main, {**theirs, **OTHER})
        refused(dbp, g, main, path, "没提交的内容和 main 的新提交改了同一个文件", name, "什么都没改")
        git(main, "reset", "-q", "--hard", begin)
        git(path, "checkout", "-q", "--", ".")
        for rel in mine:
            if not git(path, "ls-files", "--", rel):
                (path / rel).unlink()
        assert everything(path) == clean, how
    if own:  # 没有占住：照常可以评审
        assert judge(dbp, g, "fail")["role"] == "reviewer"


def test_conflict_with_own_commits_is_undone(main, g, dbp, path):  # noqa: F811
    """提交过的内容有冲突：撤回合并，没提交的内容也还在。人合并好以后再点一次，只更新同步点。"""
    work(dbp, g, path, {"app.py": "print('hi')\n"})
    commit_all(path, "第一轮")
    judge(dbp, g, "fail")
    work(dbp, g, path, {"new.txt": "没提交的\n", **first("shared.txt")})
    to = advance(main, {"app.py": "print('main')\n", **NEWS})
    refused(dbp, g, main, path, "有冲突", "app.py", "合并已经撤回")
    commit_all(path, "人先提交")
    subprocess.run(["git", "merge", "main"], cwd=path, capture_output=True, timeout=30)
    refused(dbp, g, main, path, "没做完的合并")
    write(path, {"app.py": "print('hi main')\n"})
    commit_all(path, "人解决冲突")
    mine = head(path)
    assert go(dbp, g)["done"] and head(path) == mine
    synced(path, dbp, to)
    judge(dbp, g, "pass")
    finish(main, dbp, g)


def test_staged_changes(main, g, dbp, path):  # noqa: F811
    """暂存过的改动：快进时照样保留；要产生合并提交时 git 不肯合并，什么都不变。"""
    work(dbp, g, path, {"new.txt": "暂存过的\n"})
    git(path, "add", "new.txt")
    to = advance(main, NEWS)
    assert go(dbp, g)["done"] and git(path, "status", "--porcelain") == "A  new.txt\n"
    synced(path, dbp, to)
    commit_all(path, "第一轮")
    write(path, {"two.txt": "又暂存的\n"})
    git(path, "add", "two.txt")
    advance(main, OTHER)
    refused(dbp, g, main, path, "没有把 main 的新提交", "two.txt")


@pytest.mark.host  # 要让 git 真的运行钩子，沙箱里启动不了 sh
def test_merge_hook_failure_changes_nothing(main, g, dbp, path):  # noqa: F811
    work(dbp, g, path, {"one.txt": "第一轮\n"})
    commit_all(path, "第一轮")
    write(path, {"new.txt": "没提交的\n"})
    advance(main, NEWS)
    file = hook(main, "pre-merge-commit", "echo MERGE-HOOK-NO\nexit 1\n")
    refused(dbp, g, main, path, "MERGE-HOOK-NO")
    file.unlink()
    assert go(dbp, g)["done"] and (path / "new.txt").read_text(encoding="utf-8") == "没提交的\n"


# ---------- 受保护路径按新的同步点算 ----------


def test_protected_paths_follow_new_sync_commit(main, g, dbp, path):  # noqa: F811
    work(dbp, g, path, {"new.txt": "x\n"})
    look = lambda: scheduler.protected_changes(worktree.git_for(dbp, g, 1), scheduler.BASE)  # noqa: E731
    advance(main, RULES)
    git(path, "merge", "-q", "--ff-only", "main")  # 只合并、不更新同步点时，会被当成任务改的
    assert sorted(look()) == [".nexus/CONFIRMED.md（已提交）", "AGENTS.md（已提交）"]
    assert go(dbp, g)["done"] and look() == []
    write(path, {"AGENTS.md": "agent 改的\n"})  # 真的是 agent 改的，照样查得出来
    assert look() == ["AGENTS.md"]
    git(path, "commit", "-q", "--no-verify", "-am", "藏进提交里")
    assert look() == ["AGENTS.md（已提交）"]


# ---------- 不能同步的时候 ----------


def test_refused_while_someone_holds_it_or_later(main, g, dbp, path):  # noqa: F811
    advance(main, NEWS)
    nx.claim(dbp, g, "codex", 1)
    write(path, {"new.txt": "x\n"})
    refused(dbp, g, main, path, "当前状态为 doing，不能同步规则")
    nx.submit(dbp, g, "codex", 1, "做完")
    nx.claim(dbp, g, "claude", 1)
    refused(dbp, g, main, path, "当前状态为 reviewing，不能同步规则")
    nx.submit(dbp, g, "claude", 1, "通过", verdict="pass")
    refused(dbp, g, main, path, "当前状态为 approve，不能同步规则")
    nx.block(dbp, g, 1)
    refused(dbp, g, main, path, "当前状态为 blocked，不能同步规则")


def test_other_refusals(main, g, dbp, path):  # noqa: F811
    begin = head(main)
    was = advance(main, NEWS)
    git(main, "checkout", "-q", "-b", "elsewhere")
    refused(dbp, g, main, path, "不在目标分支 main 上")
    git(main, "checkout", "-q", "main")
    git(main, "reset", "-q", "--hard", f"{begin}~1")
    refused(dbp, g, main, path, "改过历史")
    git(main, "reset", "-q", "--hard", was)
    git(path, "checkout", "-q", "-b", "other")
    refused(dbp, g, main, path, "不在任务分支")
    git(path, "checkout", "-q", "task/T-001")
    with commit._lock, pytest.raises(NexusError, match="另一个提交"):
        go(dbp, g)
    assert not nx.syncing(dbp, 1) and go(dbp, g)["done"]


def test_nothing_new_changes_nothing(main, g, dbp, path):  # noqa: F811
    before = everything(path), nx.task_detail(dbp, 1), worktree.record(dbp, 1)
    out = go(dbp, g)
    assert (out["done"], out["count"], out["rules"]) == (False, 0, [])
    assert (everything(path), nx.task_detail(dbp, 1), worktree.record(dbp, 1)) == before and not nx.syncing(dbp, 1)


# ---------- 同步和领取同时发生 ----------


def pause_git(monkeypatch) -> tuple[threading.Event, threading.Event]:
    """合并执行之前停住：返回 (已经走到这里, 放行)。"""
    real, there, on = commit._git, threading.Event(), threading.Event()

    def slow(at, args, *rest):
        there.set()
        assert on.wait(30)
        return real(at, args, *rest)

    monkeypatch.setattr(commit, "_git", slow)
    return there, on


def in_thread(f) -> tuple[threading.Thread, list]:
    out = []

    def run():
        try:
            out.append(f())
        except NexusError as e:
            out.append(str(e))

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    return worker, out


@pytest.mark.parametrize("status,agent", [("todo", "codex"), ("review", "claude")])
def test_claim_during_sync_is_refused(main, g, dbp, path, monkeypatch, status, agent):  # noqa: F811
    if status == "review":
        work(dbp, g, path, {"new.txt": "x\n"})
    to, before = advance(main, NEWS), nx.task_detail(dbp, 1)
    there, on = pause_git(monkeypatch)
    worker, out = in_thread(lambda: go(dbp, g))
    assert there.wait(30)
    with pytest.raises(NexusError, match="正在同步规则，现在不能领取"):
        nx.claim(dbp, g, agent, 1)
    assert nx.task_detail(dbp, 1) == before
    on.set()
    worker.join(30)
    assert out[0]["done"] and task(dbp)["status"] == status
    synced(path, dbp, to)
    assert nx.claim(dbp, g, agent, 1)["task"]["base_commit"] == to


def test_sync_during_claim_is_refused(main, g, dbp, path, monkeypatch):  # noqa: F811
    """领取的事务已经开始、还没写完时点同步：等它写完，然后拒绝。"""
    advance(main, NEWS)
    before, real, there, on = everything(path), Git.dirty, threading.Event(), threading.Event()

    def slow(self):
        there.set()
        assert on.wait(30)
        return real(self)

    monkeypatch.setattr(Git, "dirty", slow)
    claiming, got = in_thread(lambda: nx.claim(dbp, g, "codex", 1))
    assert there.wait(30)
    syncing, out = in_thread(lambda: go(dbp, g))
    syncing.join(0.5)
    assert syncing.is_alive() and not out  # 在等任务库的写锁
    on.set()
    claiming.join(30), syncing.join(30)
    assert got[0]["role"] == "implementer" and "当前状态为 doing，不能同步规则" in out[0]
    assert task(dbp)["status"] == "doing" and everything(path) == before and not nx.syncing(dbp, 1)


# ---------- 中途断了 ----------


@pytest.mark.parametrize("own", [False, True], ids=["快进", "合并提交"])
@pytest.mark.parametrize("again", [False, True], ids=["直接接着做", "目标分支又前进"])
def test_continue_after_interruption(main, g, dbp, path, client, own, again):  # noqa: F811
    """已经合并、还没更新同步点就断了：不能领取（否则 main 带来的规则改动会算到 agent 头上），再点一次接着做。"""
    if own:
        work(dbp, g, path, {"one.txt": "第一轮\n"})
        commit_all(path, "第一轮")
        judge(dbp, g, "fail")
    old, to = worktree.record(dbp, 1)["sync_commit"], advance(main, NEWS)
    with pytest.MonkeyPatch.context() as m:
        m.setattr(nx, "rules_synced", lambda *a: (_ for _ in ()).throw(Crash))
        with pytest.raises(Crash):
            go(dbp, g)
    assert worktree.record(dbp, 1)["sync_commit"] == old and head(path) != old and nx.syncing(dbp, 1)
    with pytest.raises(NexusError, match="再点一次「同步规则」"):
        nx.claim(dbp, g, "codex", 1)
    behind = client.get("/api/state").json()["tasks"][0]["behind"]
    assert behind["held"] is behind["can"] is True
    git(main, "checkout", "-q", "-b", "elsewhere")
    with pytest.raises(NexusError, match="不在目标分支"):  # 又没做成：继续占着
        go(dbp, g)
    assert nx.syncing(dbp, 1)
    git(main, "checkout", "-q", "main")
    if again:
        to = advance(main, {"even-later.txt": "x\n"})
    was = head(path)
    assert go(dbp, g)["done"] and (head(path) != was) is again
    synced(path, dbp, to)
    assert nx.claim(dbp, g, "codex", 1)["role"] == "implementer"


def test_killed_before_merge(main, g, dbp, path):  # noqa: F811
    """占住以后、合并之前看板被结束：标记留着，再点一次就好；没做成也会放开。"""
    nx.hold_sync(dbp, 1)
    work_file = {"later.txt": "我的\n"}
    write(path, work_file)
    advance(main, NEWS)
    with pytest.raises(NexusError, match="later.txt"):
        go(dbp, g)
    assert not nx.syncing(dbp, 1)
    nx.hold_sync(dbp, 1)
    (path / "later.txt").unlink()
    assert go(dbp, g)["done"] and not nx.syncing(dbp, 1)


# ---------- 看板接口 ----------


def behind(client) -> dict:
    return client.get("/api/state").json()["tasks"][0]["behind"]


def test_state_and_button(main, g, dbp, path, client):  # noqa: F811
    assert behind(client) == {"count": 0, "rules": [], "problem": "", "held": False, "can": False}
    toml = (main / ".nexus" / "auto.toml").read_text(encoding="utf-8")
    advance(main, {".nexus/auto.toml": toml.replace("max_rounds = 3", 'max_rounds = 3\nprotected = ["Docs/rules", "x.toml"]'), "docs/x.md": "不算\n"})
    to = advance(main, {**RULES, "CLAUDE.md": "x\n", "SPEC.md": "x\n", "docs/rules/a.md": "x\n", "X.toml": "x\n", "docs/rules.md": "不算\n",
                        "sub/AGENTS.md": "不算\n", "later.txt": "x\n"})
    assert behind(client) == {"count": 2, "problem": "", "held": False, "can": True, "rules": sorted(
        [".nexus/CONFIRMED.md", ".nexus/auto.toml", "AGENTS.md", "CLAUDE.md", "SPEC.md", "X.toml", "docs/rules/a.md"])}
    nx.claim(dbp, g, "codex", 1)
    assert behind(client)["count"] == 2 and behind(client)["can"] is False  # 实现中：照样显示，不能点
    r = client.post("/api/tasks/T-001/sync-rules")
    assert r.status_code == 400 and "不能同步规则" in r.json()["error"]
    nx.release(dbp, g, 1)
    r = client.post("/api/tasks/T-001/sync-rules", json={"commit": "HEAD~1", "path": "C:/", "target": "other"})  # 请求里只有任务号有用
    assert r.status_code == 200 and (r.json()["done"], r.json()["commit"], r.json()["task"]["status"]) == (True, to, "todo"), r.text
    assert behind(client) == {"count": 0, "rules": [], "problem": "", "held": False, "can": False}
    synced(path, dbp, to)


def test_task_records_are_not_rules(main, g, dbp, path, client):  # noqa: F811
    """每完成一个任务，main 上都会多一份任务记录：照样算新提交，但不列成改过的规则文件。真的规则文件照旧列出。"""
    advance(main, {".nexus/tasks/T-098.md": "别的任务\n", ".nexus/tasks/T-099.md": "别的任务\n"})
    assert behind(client) == {"count": 1, "rules": [], "problem": "", "held": False, "can": True}
    advance(main, {**RULES, ".nexus/tasks.md": "不在那个目录里\n", ".nexus/tasks/T-098.md": "又改了\n"})
    real = sorted([*RULES, ".nexus/tasks.md"])
    assert (behind(client)["count"], behind(client)["rules"]) == (2, real)
    assert go(dbp, g)["rules"] == real and "T-098" not in last(dbp)[1]


@pytest.mark.parametrize("packed", [False, True], ids=["单独的引用文件", "打包过的引用"])
def test_state_starts_no_git_until_target_moves(main, g, dbp, path, client, monkeypatch, packed):  # noqa: F811
    seen, popen = [], subprocess.Popen

    class Spy(popen):
        def __init__(self, args, *rest, **kw):
            seen.append([str(a) for a in args])
            super().__init__(args, *rest, **kw)

    def refresh() -> int:
        for _ in range(2):
            behind(client)
        monkeypatch.setattr(subprocess, "Popen", Spy)
        seen.clear()
        for _ in range(3):
            behind(client)
        monkeypatch.setattr(subprocess, "Popen", popen)
        return len(seen)

    def pack() -> None:
        if packed:
            git(main, "pack-refs", "--all")
            assert not (main / ".git" / "refs" / "heads" / "main").exists()

    pack()
    behind(client)
    assert refresh() == 0
    advance(main, NEWS)
    pack()
    assert behind(client)["count"] == 1 and refresh() == 0


def test_state_reports_rewritten_history(main, g, dbp, path, client):  # noqa: F811
    git(main, "reset", "-q", "--hard", "HEAD~1")
    assert "改过历史" in behind(client)["problem"] and behind(client)["can"] is False


def test_task_without_dir_is_not_affected(main, g, dbp, client):  # noqa: F811
    nx.create_task(dbp, "加功能", "规格")
    before = nx.task_detail(dbp, 1)
    assert "behind" not in client.get("/api/state").json()["tasks"][0]
    r = client.post("/api/tasks/1/sync-rules")
    assert r.status_code == 400 and "没有任务目录" in r.json()["error"]
    assert nx.task_detail(dbp, 1) == before and nx.claim(dbp, g, "codex", 1)["role"] == "implementer"


def test_not_while_a_call_is_running(main, g, dbp, path, client):  # noqa: F811
    advance(main, NEWS)
    client.app.state.auto.running = {"task": "T-001", "agent": "claude", "role": "first"}
    r = client.post("/api/tasks/1/sync-rules")
    client.app.state.auto.running = None
    assert r.status_code == 400 and "正要调起 T-001" in r.json()["error"] and not nx.syncing(dbp, 1)
    assert client.post("/api/tasks/1/sync-rules").json()["done"]


# ---------- 任务库 ----------


def test_old_db_gets_the_new_table(tmp_path):
    path = tmp_path / "old.db"
    old = re.sub(r"CREATE TABLE IF NOT EXISTS syncing\(.*?\n", "", nx.SCHEMA)
    assert "syncing" not in old
    conn = sqlite3.connect(path)
    conn.executescript(old)
    conn.close()
    nx.create_task(path, "旧任务", "旧规格")
    before = nx.task_detail(path, 1)
    nx.init_db(path)
    assert not nx.syncing(path, 1) and nx.task_detail(path, 1) == before
