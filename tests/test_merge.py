"""T-106：有任务目录的任务提交到任务分支、合并回目标分支并清理。仓库和任务目录都在 tmp_path 里。"""

import ast
import subprocess
from pathlib import Path

import pytest

from nexus import commit, config, integrity, merge, web, worktree
from nexus import db as nx
from nexus.db import NexusError
from nexus.gitops import Git

from .conftest import ROOT, board, commit_all, copied, git, init_repo, with_task
from .test_worktree import Busy, windows

BRANCH, MSG, MD = "task/T-001", "feat: 加功能 (T-001)", ".nexus/tasks/T-001.md"


def main_repo(repo: Path) -> None:
    init_repo(repo)
    git(repo, "branch", "-M", "main")


def start_task(folder: Path, build) -> tuple[Path, Git, Path]:
    """在 folder 里建仓库（build）、任务库和 T-001 的任务目录，都用真实的流程；给 with_task 的模板用。返回 (任务库, 主目录的 Git, 任务目录)。"""
    g, dbp = Git(copied(folder / "repo", build)), folder / "nexus.db"
    nx.init_db(dbp)
    return dbp, g, Path(worktree.create_task(dbp, g, nx.create_task(dbp, "加功能", "规格"))["worktree"])


def approved_task(folder: Path) -> None:
    review(*start_task(folder, main_repo))


@pytest.fixture
def main(tmp_path) -> Path:
    return copied(tmp_path / "repo", main_repo)


@pytest.fixture
def g(main) -> Git:
    return Git(main)


@pytest.fixture
def path(main, dbp) -> Path:
    """T-001 的任务目录：已经实现并评审通过，还没提交。"""
    return with_task(main, dbp, approved_task)


@pytest.fixture
def client(main, dbp):
    with board(web.create_app(config.Config(project=main, db=dbp, agent=None, stale_min=45, web_port=8765))) as c:
        yield c


def edit(where: Path, text="print('hi')\n") -> None:
    (where / "app.py").write_text(text, encoding="utf-8")
    (where / "new.txt").write_text("新文件\n", encoding="utf-8")


def review(dbp, g, where, change=edit) -> None:
    nx.claim(dbp, g, "codex", 1)
    change(where)
    nx.submit(dbp, g, "codex", 1, "做完")
    nx.claim(dbp, g, "claude", 1)
    nx.submit(dbp, g, "claude", 1, "通过", verdict="pass")


def post(client, tests=True):
    return client.post("/api/tasks/1/commit", json={"message": MSG, "tests_confirmed": tests})


def go(dbp, g) -> dict:
    return merge.commit_done(dbp, g, 1, MSG, True)


def head(where: Path, ref="HEAD") -> str:
    return git(where, "rev-parse", ref).strip()


def task(dbp) -> dict:
    return nx.task_detail(dbp, 1)["task"]


def last(dbp) -> tuple[str, str]:
    e = nx.task_detail(dbp, 1)["events"][-1]
    return e["action"], e["detail"]


def shown(client) -> dict | None:
    return client.get("/api/state").json()["tasks"][0].get("merge")


def hook(main: Path, name: str, body: str) -> Path:
    file = main / ".git" / "hooks" / name
    file.parent.mkdir(exist_ok=True)
    file.write_text("#!/bin/sh\n" + body, encoding="utf-8", newline="\n")
    file.chmod(0o755)
    return file


def changes(main: Path) -> str:
    """主目录的改动，不算看板启动时自己生成的 .nexus/chat.toml。"""
    return git(main, "status", "--porcelain", "--untracked-files=all").replace("?? .nexus/chat.toml\n", "")


def finished(main: Path, dbp, path: Path, start: str, action="done") -> None:
    """正好多了一个任务提交和一个合并提交，内容一致，任务目录、任务分支和记录都没了，主目录干净。"""
    tip = head(main, "main")
    assert git(main, "rev-list", "--count", f"{start}..main").strip() == "2"
    merged, first, second = git(main, "rev-list", "--parents", "-n", "1", tip).split()
    assert first == start and git(main, "rev-list", "--parents", "-n", "1", second).split()[1:] == [start]
    assert head(main, f"{tip}^{{tree}}") == head(main, f"{second}^{{tree}}")
    assert (task(dbp)["status"], task(dbp)["done_commit"], last(dbp)[0]) == ("done", merged, action)
    assert not path.exists() and git(main, "branch", "--list", "task/*") == "" and worktree.record(dbp, 1) is None
    assert changes(main) == "" and not (main / ".git" / "MERGE_HEAD").exists()
    assert not any(path.parent.iterdir()) and not commit._lock.locked()


# ---------- 正常情况 ----------


def test_one_click_commits_merges_and_cleans(main, dbp, path, client):
    start, reviewed = head(main), {n: (path / n).read_bytes() for n in ("app.py", "new.txt", MD)}
    p = client.get("/api/tasks/1/commit-preview").json()
    assert p["problems"] == [] and p["committed"] is False and p["merge"] == {"target": "main", "problems": []}
    assert p["files"] == [{"path": "app.py", "status": "修改"}, {"path": "new.txt", "status": "新增"}] and shown(client) is None
    r = post(client)
    assert r.status_code == 200, r.text
    finished(main, dbp, path, start)
    out = r.json()
    assert out["clean"] == {"status": "已清理", "reason": None, "branch_kept": None}
    assert (out["merge"], out["commit"]) == (head(main), head(main, "main^2")) and out["task"]["status"] == "done"
    assert last(dbp) == ("done", "已核对") and {n: (main / n).read_bytes() for n in reviewed} == reviewed
    assert git(main, "log", "-2", "--format=%s", "--topo-order").splitlines() == ["merge: 加功能 (T-001)", MSG]
    assert shown(client) is None


def test_task_without_dir_goes_straight_to_old_code(main, g, dbp, client, monkeypatch):
    nx.create_task(dbp, "加功能", "规格")
    review(dbp, g, main)
    monkeypatch.setattr(merge, "_run", None)
    assert merge.preview(dbp, g, 1) == commit.preview(dbp, g, 1)
    assert set(merge.preview(dbp, g, 1)) == {"files", "task_md", "message", "problems", "tests"}
    r = post(client)
    assert r.status_code == 200 and set(r.json()) == {"task", "commit"} and r.json()["commit"] == head(main)
    assert "没有要清理的任务目录" in client.post("/api/tasks/1/clean").json()["error"]


# ---------- 四种不合并的情况 ----------


def off_target(main):
    git(main, "checkout", "-q", "-b", "elsewhere")
    return lambda: git(main, "checkout", "-q", "main")


def advanced(main):
    start = head(main)
    (main / "later.txt").write_text("x", encoding="utf-8")
    commit_all(main, "later")
    git(main, "branch", "later")
    return lambda: git(main, "reset", "-q", "--keep", start)  # 按提示退回同步点


def dirty(main):
    (main / "mine.txt").write_text("我的", encoding="utf-8")
    return (main / "mine.txt").unlink


def merging(main):
    git(main, "checkout", "-q", "-b", "side")
    (main / "side.txt").write_text("x", encoding="utf-8")
    commit_all(main, "side")
    git(main, "checkout", "-q", "main")
    git(main, "merge", "-q", "--no-ff", "--no-commit", "side")
    return lambda: git(main, "merge", "--abort")


BLOCKED = {off_target: "不在目标分支 main 上", advanced: "不是这个任务的同步点", dirty: "mine.txt", merging: "没做完的合并"}


@pytest.mark.parametrize("how", BLOCKED, ids=lambda f: f.__name__)
def test_not_merged_until_handled(main, dbp, path, client, how):
    start = head(main)
    undo, was = how(main), (git(main, "for-each-ref", "refs/heads/main"), git(main, "status", "--porcelain"))
    [problem] = client.get("/api/tasks/1/commit-preview").json()["merge"]["problems"]
    assert BLOCKED[how] in problem
    for _ in range(2):  # 没处理就再点，结果一样，也不会多提交
        r = post(client)
        assert r.status_code == 400 and problem in r.json()["error"] and "不会重复提交" in r.json()["error"]
        assert (git(main, "for-each-ref", "refs/heads/main"), git(main, "status", "--porcelain")) == was
        assert git(path, "rev-list", "--count", f"{start}..HEAD").strip() == "1" and task(dbp)["status"] == "approve"
        assert worktree.record(dbp, 1)["ready_commit"] == head(path) and shown(client)["step"] == "committed"
    assert client.get("/api/tasks/1/commit-preview").json()["committed"] is True
    undo()
    r = post(client, tests=False)  # 只剩合并：不用再确认测试
    assert r.status_code == 200, r.text
    finished(main, dbp, path, start)


def test_nexus_folder_in_main(main, g, dbp):
    """.nexus/ 下已跟踪文件的改动照样拦下；未跟踪的不拦，但也不会被覆盖。"""
    (main / ".nexus").mkdir()
    (main / ".nexus" / "CONFIRMED.md").write_text("裁定\n", encoding="utf-8")
    commit_all(main, "rules")
    start = head(main)
    nx.create_task(dbp, "加功能", "规格")
    where = Path(worktree.create_task(dbp, g, 1)["worktree"])
    review(dbp, g, where)
    (main / ".nexus" / "CONFIRMED.md").write_text("没提交的裁定\n", encoding="utf-8")
    with pytest.raises(NexusError, match="CONFIRMED.md"):
        go(dbp, g)
    git(main, "checkout", "-q", "--", ".nexus/CONFIRMED.md")
    (main / ".nexus" / "tasks").mkdir()
    (main / MD).write_text("主目录里没提交的同名文件", encoding="utf-8")
    with pytest.raises(NexusError, match="T-001.md"):
        go(dbp, g)
    assert (main / MD).read_text(encoding="utf-8") == "主目录里没提交的同名文件" and head(main) == start
    (main / MD).unlink()
    (main / ".nexus" / "other.md").write_text("不相干", encoding="utf-8")
    assert go(dbp, g)["task"]["status"] == "done" and (main / ".nexus" / "other.md").exists()


def test_ignored_file_in_main_not_overwritten(main, g, dbp, client):
    """git status 不显示被忽略的文件，合并时 git 会直接覆盖它们。"""
    start = head(main)
    (main / "ignored.log").write_text("我的日志", encoding="utf-8")
    nx.create_task(dbp, "加功能", "规格")
    where = Path(worktree.create_task(dbp, g, 1)["worktree"])

    def change(p):
        (p / ".gitignore").write_text("", encoding="utf-8")
        (p / "ignored.log").write_text("任务的", encoding="utf-8")

    review(dbp, g, where, change)
    error = post(client).json()["error"]
    assert "合并会覆盖它们" in error and "ignored.log" in error and (main / "ignored.log").read_text(encoding="utf-8") == "我的日志"
    (main / "ignored.log").unlink()
    assert post(client).status_code == 200
    finished(main, dbp, where, start)


# ---------- 中断后接着做 ----------


class Crash(BaseException):
    """看板在这里断了。"""


def crash_at(monkeypatch, where: str) -> None:
    def boom(*a, **k):
        raise Crash

    real_set, real_git = nx.set_task_git, commit._git
    if where == "提交后":
        monkeypatch.setattr(nx, "set_task_git", lambda db, tid, row: boom() if isinstance(row, str) else real_set(db, tid, row))
    elif where == "记下就绪提交后":
        monkeypatch.setattr(merge, "_merge", boom)
    elif where == "合并后":
        monkeypatch.setattr(commit, "_git", lambda g, args, *a: (real_git(g, args, *a), args[0] == "merge" and boom()))
    elif where == "标记完成前":
        monkeypatch.setattr(nx, "mark_done", boom)
    else:
        monkeypatch.setattr(worktree, "clean_task", boom)


STEPS = {"提交后": "committed", "记下就绪提交后": "committed", "合并后": "merged", "标记完成前": "merged", "清理前": "clean"}


@pytest.mark.parametrize("where", STEPS)
def test_continue_after_interruption(main, g, dbp, path, client, where):
    start = head(main)
    with pytest.MonkeyPatch.context() as m:
        crash_at(m, where)
        with pytest.raises(Crash):
            go(dbp, g)
    assert task(dbp)["status"] == ("done" if where == "清理前" else "approve") and shown(client)["step"] == STEPS[where]
    assert git(main, "rev-list", "--count", f"{start}..{BRANCH}").strip() == "1"
    if where != "清理前":
        p = client.get("/api/tasks/1/commit-preview").json()
        assert p["committed"] is True and p["problems"] == p["merge"]["problems"] == []
        assert client.get("/api/tasks/1/diff").json()["problems"] == []  # 审查页照样能看
    r = post(client, tests=False)
    assert r.status_code == 200, r.text
    finished(main, dbp, path, start)
    assert last(dbp) == ("done", "已核对")


def test_clean_can_be_finished_from_its_own_button(main, g, dbp, path, client, monkeypatch):
    start = head(main)
    with pytest.MonkeyPatch.context() as m:
        crash_at(m, "清理前")
        with pytest.raises(Crash):
            go(dbp, g)
    assert client.post("/api/tasks/1/clean").json()["status"] == "已清理"
    finished(main, dbp, path, start)


def test_commit_added_after_merge_does_not_merge_again(main, g, dbp, path):
    """合并之后、标记完成之前断了，人又在 main 上提交过：认得出已经合并，不再合并一次。"""
    with pytest.MonkeyPatch.context() as m:
        crash_at(m, "标记完成前")
        with pytest.raises(Crash):
            go(dbp, g)
    merged = head(main)
    (main / "later.txt").write_text("x", encoding="utf-8")
    commit_all(main, "later")
    after = head(main)
    assert go(dbp, g)["merge"] == merged == task(dbp)["done_commit"] and head(main) == after and not path.exists()


def test_timeout_after_merge_was_made_is_not_a_failure(main, g, dbp, path, monkeypatch):
    start, real = head(main), commit._git

    def late(at, args, *a):
        real(at, args, *a)
        if args[0] == "merge":
            raise NexusError("git merge 超过 600 秒未完成")

    monkeypatch.setattr(commit, "_git", late)
    go(dbp, g)
    finished(main, dbp, path, start)


# ---------- 合并结果不对、钩子失败 ----------


@pytest.mark.host  # 要让 git 真的运行钩子，沙箱里启动不了 sh
def test_different_result_stops_without_rollback(main, dbp, path, client):
    start = head(main)
    file = hook(main, "post-merge", "rm -f .git/MERGE_HEAD .git/MERGE_MODE .git/MERGE_MSG\necho sneaky > sneaky.txt\ngit add sneaky.txt\n"
                                    "git commit -q --amend --no-verify --no-edit\n")  # 父提交不变，只有内容不同
    r = post(client)
    merged = head(main)
    assert r.status_code == 400 and "sneaky.txt" in r.json()["error"] and "没有回滚，也没有标记完成" in r.json()["error"]
    assert merged != start and task(dbp)["status"] == "approve" and path.exists()
    file.unlink()
    assert "sneaky.txt" in post(client).json()["error"] and head(main) == merged  # 再点还是停下，不再合并
    assert client.post("/api/tasks/1/done", json={"force": True}).status_code == 400  # 「仍然完成」也不能跳过
    git(main, "reset", "-q", "--keep", start)
    assert post(client).status_code == 200
    finished(main, dbp, path, start)


def test_unexpected_parents_stop(main, g, dbp, path, monkeypatch):
    """合并命令成功了，但目标分支上多出来的不是预期的合并提交。"""
    real = commit._git

    def other(at, args, *a):
        if args[0] == "merge":
            commit_all(main, "x") if git(main, "status", "--porcelain") else git(main, "commit", "-q", "--allow-empty", "-m", "别的提交")
        else:
            real(at, args, *a)

    monkeypatch.setattr(commit, "_git", other)
    with pytest.raises(NexusError, match="父提交不是同步点和就绪提交；没有回滚"):
        go(dbp, g)
    assert task(dbp)["status"] == "approve" and git(main, "log", "-1", "--format=%s").strip() == "别的提交"


@pytest.mark.host  # 要让 git 真的运行钩子，沙箱里启动不了 sh
def test_commit_hook_failure_restores_index(main, dbp, path, client):
    start = head(main)
    file = hook(main, "pre-commit", "echo HOOK-SAYS-NO\nexit 1\n")
    error = post(client).json()["error"]
    assert "HOOK-SAYS-NO" in error and "已撤回暂存区" in error
    assert head(path) == head(main) == start and git(path, "diff", "--cached", "--name-only") == "" and task(dbp)["status"] == "approve"
    assert worktree.record(dbp, 1)["ready_commit"] is None and shown(client) is None
    file.unlink()
    assert post(client).status_code == 200
    finished(main, dbp, path, start)


@pytest.mark.host  # 两组都要让 git 真的运行钩子，沙箱里启动不了 sh
@pytest.mark.parametrize("name,only", [("pre-merge-commit", ""), ("commit-msg", "grep -q '^merge' \"$1\" || exit 0\n")])
def test_merge_hook_failure_is_undone(main, dbp, path, client, name, only):
    start = head(main)
    file = hook(main, name, only + "echo MERGE-HOOK-NO\nexit 1\n")  # commit-msg 在任务目录提交时也会运行，那次放行
    error = post(client).json()["error"]
    assert "MERGE-HOOK-NO" in error and "主目录恢复原样" in error
    assert head(main) == start and changes(main) == "" and not (main / ".git" / "MERGE_HEAD").exists()
    assert task(dbp)["status"] == "approve" and shown(client)["step"] == "committed"
    file.unlink()
    assert post(client).status_code == 200
    finished(main, dbp, path, start)


# ---------- 清理 ----------


@windows
def test_busy_dir_done_but_pending(main, dbp, path, client):
    start = head(main)
    with Busy(path / "app.py"):
        r = post(client)
        assert r.status_code == 200 and r.json()["clean"]["status"] == "待清理" and "被占用" in r.json()["clean"]["reason"]
        assert task(dbp)["status"] == "done" and path.exists() and shown(client)["step"] == "clean"
        assert client.post("/api/tasks/1/clean").json()["status"] == "待清理"
    assert client.post("/api/tasks/1/clean").json()["status"] == "已清理"
    finished(main, dbp, path, start)


def test_leftovers_are_reported_not_deleted(main, dbp, path, client):
    (path / ".nexus" / "mine.md").write_text("没提交的", encoding="utf-8")
    r = post(client)
    assert r.status_code == 200 and r.json()["clean"]["status"] == "待清理" and "mine.md" in r.json()["clean"]["reason"]
    assert task(dbp)["status"] == "done" and (path / ".nexus" / "mine.md").exists()


@pytest.mark.parametrize("action,status", [("reject", "todo"), ("block", "blocked")])
def test_rejected_or_blocked_keeps_dir(main, dbp, path, client, action, status):
    assert client.post(f"/api/tasks/1/{action}").status_code == 200
    assert client.post("/api/tasks/1/clean").status_code == 400 and post(client).status_code == 400
    assert task(dbp)["status"] == status and (path / "new.txt").exists() and worktree.record(dbp, 1)


# ---------- 返工、人自己提交 ----------


@pytest.mark.parametrize("again", [True, False], ids=["有新改动", "没有新改动"])
def test_rework_after_commit(main, g, dbp, path, client, again):
    """第一轮已经提交到任务分支、因为主目录不干净没合并，打回后又做了一轮。没有新改动时清单为空，只多提交任务文档。"""
    start = head(main)
    undo = dirty(main)
    post(client)
    first = head(path)
    nx.reject(dbp, 1)
    review(dbp, g, path, lambda p: edit(p, "print('第二轮')\n") if again else None)
    assert client.get("/api/tasks/1/commit-preview").json()["committed"] is False and (shown(client) is None) is again
    undo()
    r = post(client)
    assert r.status_code == 200, r.text
    assert git(main, "rev-list", "--count", f"{start}..main").strip() == "3" and head(main, "main^2~1") == first
    assert last(dbp) == ("done", "已核对") and not path.exists() and changes(main) == ""
    assert ("第二轮" in (main / "app.py").read_text(encoding="utf-8")) is again


def test_human_committed_same_content(main, dbp, path, client):
    start = head(main)
    r = client.post("/api/tasks/1/done", json={})
    assert r.status_code == 400 and "还没有全部提交" in r.json()["error"]
    git(path, "add", "app.py", "new.txt")
    git(path, "commit", "-q", "-m", "人提交的")
    for r in (client.post("/api/tasks/1/done", json={}), post(client)):
        assert r.status_code == 400 and MD in r.json()["error"] and head(main) == start  # 漏了任务文档
    commit_all(path, "文档")
    r = client.post("/api/tasks/1/done", json={})
    assert r.status_code == 200 and r.json()["status"] == "done" and r.json()["clean"]["status"] == "已清理"
    assert last(dbp) == ("done", "已核对") and git(main, "log", "-1", "--format=%s", "main^2").strip() == "文档"


def test_human_committed_other_content_needs_confirmation(main, dbp, path, client):
    start = head(main)
    (path / "extra.txt").write_text("没评审过", encoding="utf-8")
    (path / ".nexus" / "auto.toml").write_text("[auto]\n", encoding="utf-8")
    commit_all(path, "人提交的")
    want = [{"path": "extra.txt", "reason": integrity.EXTRA}, {"path": ".nexus/auto.toml", "reason": integrity.HIDDEN}]
    for r in (post(client), client.post("/api/tasks/1/done", json={})):
        assert r.status_code == 409 and r.json()["mismatch"] == want and head(main) == start
    undo = dirty(main)
    assert "mine.txt" in client.post("/api/tasks/1/done", json={"force": True}).json()["error"]
    undo()
    r = post(client)  # 已经确认过，接着合并，不再问一遍
    assert r.status_code == 200, r.text
    finished(main, dbp, path, start, "done_unverified")
    assert "extra.txt" in last(dbp)[1] and ".nexus/auto.toml" in last(dbp)[1]


@pytest.mark.host  # 要让 git 真的运行钩子，沙箱里启动不了 sh
def test_hook_adds_file_to_task_commit(main, dbp, path, client):
    """提交钩子往任务提交里加了东西：提交保留，和人自己提交过的一样由人确认。"""
    start = head(main)
    hook(main, "pre-commit", "echo x > extra.txt\ngit add extra.txt\n")
    r = post(client)
    assert r.status_code == 409 and r.json()["mismatch"] == [{"path": "extra.txt", "reason": integrity.EXTRA}] and head(main) == start
    assert client.post("/api/tasks/1/done", json={"force": True}).status_code == 200
    finished(main, dbp, path, start, "done_unverified")


def test_changes_after_commit_refused(main, dbp, path, client):
    undo = dirty(main)
    post(client)
    undo()
    (path / "app.py").write_text("提交之后又改", encoding="utf-8")
    for r in (post(client), client.post("/api/tasks/1/done", json={"force": True})):
        assert r.status_code == 400 and task(dbp)["status"] == "approve"
    git(path, "checkout", "-q", "--", "app.py")
    assert post(client).status_code == 200


def test_one_at_a_time_and_moved_dir(main, g, dbp, path):
    with commit._lock, pytest.raises(NexusError, match="另一个提交或推送正在进行"):
        go(dbp, g)
    path.rename(path.with_name("moved"))
    with pytest.raises(nx.Moved):
        go(dbp, g)
    assert not commit._lock.locked() and task(dbp)["status"] == "approve"


# ---------- git 命令和行数 ----------


def test_git_commands_match_ruling(main, g, dbp, path, monkeypatch):
    """CONFIRMED.md「任务独立目录 G4」：主目录里只有 merge --no-ff -m <说明> <就绪提交> 和 merge --abort 两种写操作。"""
    seen, popen = [], subprocess.Popen

    class Spy(popen):
        def __init__(self, args, *rest, **kw):
            if "git" in Path(str(args[0])).name.lower():
                seen.append((Path(kw["cwd"]).resolve(), [str(a) for a in args]))
            super().__init__(args, *rest, **kw)

    file = hook(main, "pre-merge-commit", "exit 1\n")
    monkeypatch.setattr(subprocess, "Popen", Spy)
    with pytest.raises(NexusError):
        go(dbp, g)
    file.unlink()
    ready = head(path)
    go(dbp, g)
    monkeypatch.undo()
    reads = {"config", "diff", "for-each-ref", "ls-files", "ls-tree", "merge-base", "rev-list", "rev-parse", "show", "status", "symbolic-ref"}
    writes = set()
    for cwd, argv in seen:
        args = argv[1:]
        while args[0] == "-c" or args[0].startswith("--config-env="):
            args = args[2 if args[0] == "-c" else 1:]
        if cwd == main.resolve() and args[0] not in reads and args[:2] != ["worktree", "list"]:
            writes.add(tuple("<就绪提交>" if a == ready else a for a in args))
    cleaning = {("worktree", "remove", str(path)), ("branch", "-d", BRANCH)}  # worktree.py 的，见 test_worktree.py
    assert writes - cleaning == {("merge", "--no-ff", "-m", "merge: 加功能 (T-001)", "<就绪提交>"), ("merge", "--abort")}


def test_git_commands_in_source():
    """merge.py 源码里交给 git 的全部命令；写操作只经过 commit._git。"""
    tree, reads, writes = ast.parse(Path(merge.__file__).read_text(encoding="utf-8")), set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "attr", "") in ("_run", "_text"):
            reads.add(node.args[0].value)
        elif isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "_git":
            writes.add(tuple(a.value if isinstance(a, ast.Constant) else f"<{type(a).__name__}>" for a in node.args[1].elts))
    assert writes == {("merge", "--no-ff", "-m", "<JoinedStr>", "<Name>"), ("merge", "--abort")}
    assert reads == {"rev-parse", "rev-list", "status", "diff", "ls-files"}
    source = Path(merge.__file__).read_text(encoding="utf-8")
    assert "subprocess" not in source and "--no-verify" not in source and "--force" not in source


def test_line_budgets():
    """CONFIRMED.md「任务独立目录 G4」；web.py 在「G4 收尾」里再增加不超过 10 行；「同步目标分支 G5」：merge.py 215；「G5 预算调整」：web.py 再增加不超过 25 行；
    「会话凭据」：web.py 322 → 350；「用 API 接入模型」：web.py 350 → 360；「安装和首次使用向导」：web.py 360 → 370。"""
    size = lambda name: len((ROOT / "nexus" / name).read_text(encoding="utf-8").splitlines())  # noqa: E731
    assert size("merge.py") <= 215 and size("commit.py") <= 240 and size("integrity.py") <= 205 and size("web.py") <= 370
