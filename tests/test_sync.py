"""T-111：把目标分支的新提交合进任务分支。仓库和任务目录都在 tmp_path 里。"""

import ast
import subprocess
from pathlib import Path

import pytest

from nexus import commit, integrity, merge, sync, worktree
from nexus import db as nx
from nexus.auto import checks
from nexus.auto import globals as shared
from nexus.db import NexusError
from nexus.gitops import Git

from .conftest import ROOT, commit_all, copied, git, with_task
from .test_merge import MD, MSG, Crash, head, hook, last, main_repo, review, start_task, task

LINES = [f"第 {i} 行\n" for i in range(20)]
AUTO = '[auto]\nmax_rounds = 3\n\n[tests]\ncommand = ["python", "-m", "pytest"]\n'


def write(where: Path, files: dict) -> None:
    for rel, text in files.items():
        (where / rel).parent.mkdir(parents=True, exist_ok=True)
        if text is None:
            (where / rel).unlink()
        else:
            (where / rel).write_text(text, encoding="utf-8", newline="\n")


def advance(main: Path, files: dict) -> str:
    """目标分支多一个提交。"""
    write(main, files)
    commit_all(main, "main 上的新提交")
    return head(main)


def rules_repo(repo: Path) -> None:
    main_repo(repo)
    advance(repo, {"shared.txt": "".join(LINES), "SPEC.md": "".join(LINES), "AGENTS.md": "协议\n", "d/a.txt": "".join(LINES),
                   ".nexus/CONFIRMED.md": "裁定\n", ".nexus/auto.toml": AUTO})


def new_task(folder: Path) -> None:
    """with_task 的模板：T-001 有任务目录，还没开始。"""
    start_task(folder, rules_repo)


def approved_task(folder: Path) -> None:
    """with_task 的模板：T-001 改了 app.py、新增 new.txt，已经评审通过，还没提交。"""
    review(*start_task(folder, rules_repo), lambda p: write(p, {"app.py": "print('hi')\n", "new.txt": "新文件\n"}))


@pytest.fixture
def main(tmp_path) -> Path:
    return copied(tmp_path / "repo", rules_repo)


@pytest.fixture
def g(main) -> Git:
    return Git(main)


def first(*names: str) -> dict:
    """改第一行；目标分支改最后一行时没有文字冲突。"""
    return {n: "".join(["任务改的\n", *LINES[1:]]) for n in names}


def final(*names: str) -> dict:
    return {n: "".join([*LINES[:-1], "main 改的\n"]) for n in names}


@pytest.fixture
def start(main, g, dbp):
    """建好 T-001 的任务目录，做完并评审通过，还没提交；files 是任务改的文件，不传就是 approved_task 的。返回任务目录。"""
    def go(files: dict | None = None) -> Path:
        if not files:
            return with_task(main, dbp, approved_task)
        where = with_task(main, dbp, new_task)
        review(dbp, g, where, lambda p: write(p, files))
        return where
    return go


def go(dbp, g, **kw) -> dict:
    return sync.sync(dbp, g, 1, MSG, True, **kw)


def snapshot(main: Path, path: Path | None, dbp) -> tuple:
    """全部引用（任务目录和主目录共用）、各自的 HEAD 提交和分支、工作区、任务库：用来断言什么都没改。"""
    places = [p for p in (main, path) if p]
    return (git(main, "for-each-ref"), [git(p, "status", "--porcelain=v2", "--branch", "--untracked-files=all") for p in places],
            nx.task_detail(dbp, 1), worktree.record(dbp, 1))


def synced(main: Path, path: Path, dbp, begin: str, target: str) -> None:
    """任务分支上正好多了一个任务提交和一个合并提交，父提交是任务提交和目标提交；同步点已经更新，任务目录干净。"""
    tip = head(path)
    [ready, to] = git(path, "rev-list", "--parents", "-n", "1", tip).split()[1:]
    assert to == target and git(path, "rev-list", "--parents", "-n", "1", ready).split()[1:] == [begin]
    row = worktree.record(dbp, 1)
    assert (row["sync_commit"], row["ready_commit"]) == (target, None)
    clean(path)
    assert not commit._lock.locked()


def clean(path: Path) -> None:
    assert git(path, "status", "--porcelain", "--untracked-files=all") == "" and not merge._merging(Git(path))


# ---------- 第 3.2 节的表 ----------


NEXUS_ONLY = {".nexus/tasks/T-099.md": "别的任务\n"}
OTHER = {"later.txt": "x\n"}


def test_row_target_not_advanced(main, g, dbp, start):
    path = start()
    before = snapshot(main, path, dbp)
    assert sync.judge(dbp, g, 1)["result"] == sync.NONE
    out = go(dbp, g)
    assert (out["result"], out["done"], out["behind"], out["count"]) == (sync.NONE, False, 0, 0)
    assert snapshot(main, path, dbp) == before


def test_row_conflict_then_human_resolves(main, g, dbp, start):
    path = start()
    begin, to = head(main), advance(main, {"app.py": "print('main')\n"})
    for _ in range(2):  # 没处理就再执行，结果一样，不会多提交
        out = go(dbp, g)
        assert (out["result"], out["done"], out["conflicts"]) == (sync.CONFLICT, False, ["app.py"])
        clean(path)
        assert git(path, "rev-list", "--count", f"{begin}..HEAD").strip() == "1" and (path / "app.py").read_text(encoding="utf-8") == "print('hi')\n"
        assert task(dbp)["status"] == "approve" and worktree.record(dbp, 1)["sync_commit"] == begin
    with pytest.raises(NexusError, match="还没有目标分支 main 最新的 1 个提交"):
        sync.rereview(dbp, g, 1)
    p = subprocess.run(["git", "merge", "main"], cwd=path, capture_output=True, timeout=30)
    assert p.returncode == 1
    for f in (lambda: sync.rereview(dbp, g, 1), lambda: go(dbp, g)):
        with pytest.raises(NexusError, match="没做完的合并"):
            f()
    write(path, {"app.py": "print('hi main')\n"})
    commit_all(path, "人解决冲突")
    write(path, {"new.txt": "又改了\n"})
    with pytest.raises(NexusError, match="没提交的改动"):
        sync.rereview(dbp, g, 1)
    git(path, "checkout", "-q", "--", "new.txt")
    assert sync.judge(dbp, g, 1)["result"] == sync.REVIEW
    out = sync.rereview(dbp, g, 1)
    assert out["done"] and out["task"]["status"] == "review" and out["task"]["approve_manifest"] is None and out["task"]["review_fp"] is None
    synced(main, path, dbp, begin, to)
    assert last(dbp)[0] == "resync"
    nx.claim(dbp, g, "claude", 1)
    nx.submit(dbp, g, "claude", 1, "通过", verdict="pass")
    assert merge.commit_done(dbp, g, 1, MSG, True)["task"]["status"] == "done" and last(dbp) == ("done", "已核对")
    assert (main / "app.py").read_text(encoding="utf-8") == "print('hi main')\n"


def test_row_same_file_without_conflict(main, g, dbp, start):
    path = start(first("shared.txt"))
    begin, to = head(main), advance(main, {**final("shared.txt"), **OTHER})
    info = sync.judge(dbp, g, 1)
    assert (info["result"], info["both"], info["count"]) == (sync.REVIEW, ["shared.txt"], 1)
    assert info["ours"] == [MD, "shared.txt"] and info["theirs"] == ["later.txt", "shared.txt"]
    t = go(dbp, g)["task"]
    assert (t["status"], t["approve_manifest"], t["review_fp"], t["owner"], last(dbp)[0]) == ("review", None, None, None, "resync")
    synced(main, path, dbp, begin, to)
    packet = nx.claim(dbp, g, "claude", 1)["packet"]  # 评审方从新的同步点看起，只看到本任务的改动
    assert "任务改的" in packet and "later.txt" not in packet and "main 改的" not in packet.replace(" main 改的", "")


RULED = {".nexus/CONFIRMED.md": sync.KEEP, "SPEC.md": sync.TEST}  # AGENTS.md 见下一条


@pytest.mark.parametrize("rel", RULED)
def test_row_rules_changed_needs_choice(main, g, dbp, start, rel):
    path = start()
    begin, to = head(main), advance(main, {rel: "新的规则\n"})
    before = snapshot(main, path, dbp)
    info = sync.judge(dbp, g, 1)
    assert (info["result"], info["then"], info["rules"]) == (sync.CHOOSE, RULED[rel], [rel])
    out = go(dbp, g)
    assert (out["result"], out["done"]) == (sync.CHOOSE, False) and snapshot(main, path, dbp) == before
    for kw, why in (({"choice": "whatever", "seen": to}, "choice 只能是"), ({"choice": sync.UNRELATED}, "不是你选择时看到的"),
                    ({"choice": sync.UNRELATED, "seen": begin}, "不是你选择时看到的")):
        with pytest.raises(NexusError, match=why):
            go(dbp, g, **kw)
    assert snapshot(main, path, dbp) == before
    out = go(dbp, g, choice=sync.UNRELATED, seen=to)
    assert (out["result"], out["task"]["status"]) == (RULED[rel], "approve") and "和本任务无关" in last(dbp)[1]
    synced(main, path, dbp, begin, to)


def test_rules_changed_human_wants_review(main, g, dbp, start):
    path = start()
    begin, to = head(main), advance(main, {"AGENTS.md": "新的协议\n"})
    info = sync.judge(dbp, g, 1)
    assert (info["result"], info["then"], info["rules"]) == (sync.CHOOSE, sync.TEST, ["AGENTS.md"])
    assert go(dbp, g, choice=sync.REVIEW, seen=to)["task"]["status"] == "review" and last(dbp)[0] == "resync"
    synced(main, path, dbp, begin, to)


def test_row_only_nexus_folder_keeps_test_result(main, g, dbp, start, tmp_path):
    path = start()
    raw = task(dbp)["approve_manifest"]
    checks.DIRS[shared._key(dbp)] = tmp_path / "runs"
    (tmp_path / "runs" / "T-001").mkdir(parents=True)
    good = {"state": "pass", "manifest": checks._digest(raw), "command": ["python", "-m", "pytest"]}
    for bad in ({**good, "command": ["python", "-m", "pytest", "-x"]}, {k: good[k] for k in ("state", "manifest")}):  # 命令不同、没有记录命令（T-120）
        shared._write(tmp_path / "runs" / "T-001" / checks.FILE, bad)
        assert merge.preview(dbp, g, 1)["confirm_tests"] is True
        with pytest.raises(NexusError, match="我已跑过全量测试"):
            merge.commit_done(dbp, g, 1, MSG, False)
    shared._write(tmp_path / "runs" / "T-001" / checks.FILE, good)
    begin, to = head(main), advance(main, {**NEXUS_ONLY, ".nexus/auto.toml": AUTO.replace("max_rounds = 3", "max_rounds = 2")})
    out = sync.sync(dbp, g, 1, MSG, False)  # 有通过的测试结果，不用勾选
    assert (out["result"], out["task"]["status"], out["task"]["approve_manifest"], last(dbp)[0]) == (sync.KEEP, "approve", raw, "sync")
    synced(main, path, dbp, begin, to)
    p = merge.preview(dbp, g, 1)
    assert p["tests"]["state"] == "pass" and p["committed"] and p["problems"] == p["merge"]["problems"] == []
    assert merge.commit_done(dbp, g, 1, MSG, False)["task"]["status"] == "done" and last(dbp) == ("done", "已核对")
    assert head(main, "main^") == to


def test_row_otherwise_test_again(main, g, dbp, start):
    """[tests] 变了、读不了 [tests]、不只是 .nexus/、只有别的文件，结论都是要重测。前三种只看结论，执行的步骤都一样，只走最后一种。"""
    path, begin = start(), head(main)
    for files, theirs in (({".nexus/auto.toml": AUTO.replace("pytest", "unittest")}, [".nexus/auto.toml"]),
                          ({".nexus/auto.toml": "不是 TOML"}, [".nexus/auto.toml"]),
                          ({".nexus/auto.toml": AUTO, **NEXUS_ONLY, **OTHER}, [*NEXUS_ONLY, *OTHER]),  # auto.toml 改了回来，不算改过
                          (dict.fromkeys(NEXUS_ONLY), [*OTHER])):
        to = advance(main, files)
        info = sync.judge(dbp, g, 1)
        assert (info["result"], info["theirs"]) == (sync.TEST, theirs)
    out = go(dbp, g)
    assert (out["result"], out["behind"], out["task"]["status"], last(dbp)[0]) == (sync.TEST, 0, "approve", "sync")
    assert out["task"]["approve_manifest"] == integrity.dumps({"head": head(path), "files": {}})
    synced(main, path, dbp, begin, to)
    assert sync.judge(dbp, g, 1)["result"] == sync.NONE
    assert integrity.drift(worktree.git_for(dbp, g, 1), task(dbp)["approve_manifest"]) == []  # 全量测试的核对对得上


def test_first_matching_row_wins(main, g, dbp, start):
    """SPEC.md 两边都改过：同时命中「同一个文件」和「规则文件」，按前一行重新评审，不用人选。"""
    path = start(first("SPEC.md"))
    begin, to = head(main), advance(main, final("SPEC.md"))
    info = sync.judge(dbp, g, 1)
    assert (info["result"], info["both"], info["rules"]) == (sync.REVIEW, ["SPEC.md"], ["SPEC.md"])
    assert go(dbp, g)["task"]["status"] == "review"
    synced(main, path, dbp, begin, to)


def test_names_ignore_case_and_rename_is_delete_plus_add(main, g, dbp, start):
    start({"new.txt": "新文件\n", **first("shared.txt")})
    git(main, "mv", "shared.txt", "moved.txt")
    advance(main, {"NEW.TXT": "main 的\n"})
    info = sync.judge(dbp, g, 1)
    assert info["theirs"] == ["NEW.TXT", "moved.txt", "shared.txt"]
    assert (info["both"], info["result"]) == (["NEW.TXT", "shared.txt"], sync.REVIEW)


def test_judge_is_read_only(main, g, dbp, start):
    path = start()
    advance(main, OTHER)
    index = Path(git(path, "rev-parse", "--path-format=absolute", "--git-path", "index").strip())
    before, raw = snapshot(main, path, dbp), index.read_bytes()
    info = sync.judge(dbp, g, 1)
    assert (info["ours"], info["theirs"], info["result"]) == ([MD, "app.py", "new.txt"], ["later.txt"], sync.TEST)
    assert index.read_bytes() == raw and snapshot(main, path, dbp) == before


# ---------- 中断、目标分支又前进 ----------


def crash_at(m, where: str) -> None:
    def boom(*a, **k):
        raise Crash

    real_set, real_git = nx.set_task_git, commit._git
    if where == "提交后":
        m.setattr(nx, "set_task_git", lambda db, tid, row: boom() if row else real_set(db, tid, row))
    elif where == "合并后":
        m.setattr(commit, "_git", lambda at, args, *a: (real_git(at, args, *a), args[0] == "merge" and boom()))
    else:
        m.setattr(nx, "synced", boom)


CASES = {"重测": (OTHER, sync.TEST), "不用重测": (NEXUS_ONLY, sync.KEEP), "重新评审": (final("shared.txt"), sync.REVIEW)}
# 断在哪一步、同步以后是哪种结论，各自都在日常测试里：三个断点用「重测」走，另两种结论在「更新任务库前」走。其余四种组合没有另外的分支
DAILY = {("重测", "提交后"), ("重测", "合并后"), *((k, "更新任务库前") for k in CASES)}


@pytest.mark.parametrize("files,result,where", [
    pytest.param(*CASES[k], where, id=f"{k}-{where}", marks=[] if (k, where) in DAILY else pytest.mark.slow)
    for k in CASES for where in ("提交后", "合并后", "更新任务库前")])
def test_continue_after_interruption(main, g, dbp, start, where, files, result):
    path = start(first("shared.txt") if result == sync.REVIEW else None)
    begin, to, was = head(main), advance(main, files), task(dbp)
    with pytest.MonkeyPatch.context() as m:
        crash_at(m, where)
        with pytest.raises(Crash):
            go(dbp, g)
    assert task(dbp) == was and worktree.record(dbp, 1)["sync_commit"] == begin and not commit._lock.locked()
    info = sync.judge(dbp, g, 1)
    assert (info["result"], info["merged"], info["commit"]) == (result, where != "提交后", to)
    out = sync.sync(dbp, g, 1, "", False)  # 已经提交过：不用再填说明、再确认测试
    assert (out["result"], out["done"], out["behind"]) == (result, True, 0)
    synced(main, path, dbp, begin, to)


def test_database_change_is_all_or_nothing(main, g, dbp, start):
    path = start()
    begin, to = head(main), advance(main, OTHER)
    before = nx.task_detail(dbp, 1), worktree.record(dbp, 1)["sync_commit"]
    with pytest.MonkeyPatch.context() as m:
        m.setattr(nx, "_event", lambda *a: (_ for _ in ()).throw(Crash))
        with pytest.raises(Crash):
            go(dbp, g)
    assert (nx.task_detail(dbp, 1), worktree.record(dbp, 1)["sync_commit"]) == before
    go(dbp, g)
    synced(main, path, dbp, begin, to)


def test_manifest_changed_meanwhile_is_refused(main, g, dbp, start):
    start()
    was, begin = task(dbp), head(main)
    to = advance(main, OTHER)
    for args in (({**was, "approve_manifest": "{}"}, begin), (was, to)):
        with pytest.raises(NexusError, match="刚被其他操作改变"):
            nx.synced(dbp, *args, to, None, "x")
    assert task(dbp) == was and worktree.record(dbp, 1)["sync_commit"] == begin


@pytest.mark.parametrize("crash", [False, True], ids=["执行期间", "中断以后"])
def test_target_advances_again(main, g, dbp, start, crash, monkeypatch):
    """只记下真正合进来的那个提交，不会记成已经同步到最新。"""
    path = start()
    begin, to = head(main), advance(main, OTHER)
    if crash:
        with pytest.MonkeyPatch.context() as m:
            crash_at(m, "合并后")
            with pytest.raises(Crash):
                go(dbp, g)
        newest = advance(main, {"even-later.txt": "x\n"})
    else:
        real = commit._git
        monkeypatch.setattr(commit, "_git", lambda at, args, *a: (args[0] == "merge" and advance(main, {"even-later.txt": "x\n"}), real(at, args, *a)))
    out = go(dbp, g)
    monkeypatch.undo()
    newest = head(main)
    assert (out["commit"], out["behind"], out["done"]) == (to, 1, True) and newest != to
    synced(main, path, dbp, begin, to)
    info = sync.judge(dbp, g, 1)
    assert (info["result"], info["count"]) == (sync.TEST, 1)
    if crash:  # 到这里两种情况的提交和任务库都一样，后面的只走一遍
        return
    with pytest.raises(NexusError, match="不是这个任务的同步点"):
        merge.commit_done(dbp, g, 1, MSG, True)
    out = go(dbp, g)
    assert (out["commit"], out["behind"], worktree.record(dbp, 1)["sync_commit"]) == (newest, 0, newest)
    assert git(path, "rev-list", "--count", "--merges", f"{begin}..HEAD").strip() == "2"
    assert merge.commit_done(dbp, g, 1, MSG, True)["task"]["status"] == "done" and last(dbp) == ("done", "已核对")


# ---------- 拒绝、钩子、没评审过的内容 ----------


def test_task_without_dir_is_refused(main, g, dbp):
    nx.create_task(dbp, "加功能", "规格")
    review(dbp, g, main)
    before = snapshot(main, None, dbp)
    for f in (lambda: go(dbp, g), lambda: sync.judge(dbp, g, 1), lambda: sync.rereview(dbp, g, 1)):
        with pytest.raises(NexusError, match="没有任务目录"):
            f()
    assert snapshot(main, None, dbp) == before and not commit._lock.locked()


def test_other_refusals_change_nothing(main, g, dbp, start):
    path = start()
    begin = head(main)
    advance(main, {**OTHER, "ignored.log": "main 的日志\n"})
    git(main, "add", "-f", "ignored.log")
    git(main, "commit", "-q", "-m", "强制加进来的")

    def refused(why, f=lambda: go(dbp, g)):
        before = snapshot(main, path, dbp)
        with pytest.raises(NexusError, match=why):
            f()
        assert snapshot(main, path, dbp) == before

    write(path, {"ignored.log": "任务目录里的日志\n"})
    refused("ignored.log")
    assert (path / "ignored.log").read_text(encoding="utf-8") == "任务目录里的日志\n"
    (path / "ignored.log").unlink()
    write(path, {".nexus/CONFIRMED.md": "没提交的裁定\n"})
    refused("CONFIRMED.md")
    git(path, "checkout", "-q", "--", ".nexus/CONFIRMED.md")
    git(main, "checkout", "-q", "-b", "elsewhere")
    refused("不在目标分支 main 上")
    git(main, "checkout", "-q", "main")
    with commit._lock:
        refused("另一个提交")
    refused("没有勾选", lambda: sync.sync(dbp, g, 1, MSG, False))
    was = head(main)
    git(main, "reset", "-q", "--hard", f"{begin}~1")
    refused("改过历史")
    git(main, "reset", "-q", "--hard", was)
    nx.reject(dbp, 1)
    refused("需要 approve")


def test_already_merged_into_target_is_left_to_finish(main, g, dbp, start):
    """合并到目标分支以后、标记完成之前断了：不能把合并结果当成目标分支的新提交。"""
    start()
    with pytest.MonkeyPatch.context() as m:
        m.setattr(nx, "mark_done", lambda *a, **k: (_ for _ in ()).throw(Crash))
        with pytest.raises(Crash):
            merge.commit_done(dbp, g, 1, MSG, True)
    with pytest.raises(NexusError, match="都已经在目标分支 main 里了"):
        go(dbp, g)
    assert merge.commit_done(dbp, g, 1, MSG, True)["task"]["status"] == "done"


@pytest.mark.host  # 要让 git 真的运行钩子，沙箱里启动不了 sh
def test_merge_hook_failure_is_undone(main, g, dbp, start):
    path = start()
    begin, to = head(main), advance(main, OTHER)
    file = hook(main, "pre-merge-commit", "echo MERGE-HOOK-NO\nexit 1\n")
    with pytest.raises(NexusError, match="(?s)没有把 main 的新提交.*MERGE-HOOK-NO"):
        go(dbp, g)
    clean(path)
    assert git(path, "rev-list", "--count", f"{begin}..HEAD").strip() == "1" and not (path / "later.txt").exists()
    file.unlink()
    assert go(dbp, g)["result"] == sync.TEST
    synced(main, path, dbp, begin, to)


@pytest.mark.host  # 要让 git 真的运行钩子，沙箱里启动不了 sh
def test_content_added_by_merge_hook_needs_review(main, g, dbp, start):
    path = start()
    begin, to = head(main), advance(main, OTHER)
    hook(main, "post-merge", 'd=$(git rev-parse --git-dir)\nrm -f "$d/MERGE_HEAD" "$d/MERGE_MODE" "$d/MERGE_MSG"\n'
                             "echo x > sneaky.txt\ngit add sneaky.txt\ngit commit -q --amend --no-verify --no-edit\n")  # 父提交不变
    out = go(dbp, g)
    assert (out["result"], out["task"]["status"]) == (sync.REVIEW, "review") and "sneaky.txt" in last(dbp)[1]
    synced(main, path, dbp, begin, to)


@pytest.mark.host  # 要让 git 真的运行钩子，沙箱里启动不了 sh
def test_leftovers_from_merge_hook_stop_until_handled(main, g, dbp, start):
    path = start()
    begin, to = head(main), advance(main, OTHER)
    file = hook(main, "post-merge", "echo x > sneaky.txt\n")
    was = task(dbp)
    with pytest.raises(NexusError, match="又有没提交的改动"):
        go(dbp, g)
    assert task(dbp) == was and worktree.record(dbp, 1)["sync_commit"] == begin
    file.unlink()
    (path / "sneaky.txt").unlink()
    assert go(dbp, g)["result"] == sync.TEST
    synced(main, path, dbp, begin, to)


@pytest.mark.host  # 要让 git 真的运行钩子，沙箱里启动不了 sh
def test_unreviewed_commit_needs_review(main, g, dbp, start):
    """提交钩子加了东西：先按现有规则停下；人确认「仍然完成」以后再同步，要重新评审，不会变成已经核对过。"""
    path = start()
    advance(main, OTHER)
    file = hook(main, "pre-commit", "echo x > extra.txt\ngit add extra.txt\n")
    with pytest.raises(integrity.Mismatch):
        go(dbp, g)
    file.unlink()
    assert task(dbp)["status"] == "approve" and not (path / "later.txt").exists()
    with pytest.raises(NexusError, match="不是这个任务的同步点"):
        merge.done(dbp, g, 1, force=True)
    assert sync.judge(dbp, g, 1)["result"] == sync.REVIEW and go(dbp, g)["task"]["status"] == "review"


def test_resolved_conflict_is_always_reviewed(main, g, dbp, start):
    """目标分支把整个目录改了名，任务在旧目录里加了文件：有冲突，但两边没有改过同一个文件。人解决以后直接点同步也要重新评审。"""
    path = start({"d/new.txt": "新文件\n"})
    begin = head(main)
    git(main, "mv", "d", "e")
    commit_all(main, "目录改名")
    out = go(dbp, g)
    assert out["both"] == [] and out["result"] == sync.CONFLICT and out["conflicts"]
    clean(path)
    git(path, "-c", "merge.directoryRenames=false", "merge", "-q", "--no-ff", "-m", "人合并的", "main")
    out = go(dbp, g)
    assert (out["result"], out["task"]["status"]) == (sync.REVIEW, "review")
    synced(main, path, dbp, begin, head(main))


def test_rework_on_top_of_unrecorded_merge(main, g, dbp, start):
    """合并后断了，人又打回返工：新改动还没提交时不能当成 Nexus 刚合并好的；提交以后重新评审。"""
    path = start()
    to = advance(main, OTHER)
    with pytest.MonkeyPatch.context() as m:
        crash_at(m, "合并后")
        with pytest.raises(Crash):
            go(dbp, g)
    nx.reject(dbp, 1)
    review(dbp, g, path, lambda p: write(p, {"app.py": "print('第二轮')\n"}))
    was = task(dbp)
    with pytest.raises(NexusError, match="没提交的改动"):
        go(dbp, g)
    assert task(dbp) == was
    commit_all(path, "第二轮")
    assert go(dbp, g)["task"]["status"] == "review" and worktree.record(dbp, 1)["sync_commit"] == to


# ---------- git 命令和行数 ----------


def test_git_commands_match_ruling(main, g, dbp, start, monkeypatch):
    """CONFIRMED.md「同步目标分支 G5」：只在任务目录里合并和撤回合并。其余的写操作都是 commit.py 的。"""
    path = start()
    to = advance(main, {"app.py": "print('main')\n"})
    seen, popen = [], subprocess.Popen

    class Spy(popen):
        def __init__(self, args, *rest, **kw):
            if "git" in Path(str(args[0])).name.lower():
                seen.append((Path(kw["cwd"]).resolve(), [str(a) for a in args]))
            super().__init__(args, *rest, **kw)

    monkeypatch.setattr(subprocess, "Popen", Spy)
    assert go(dbp, g)["result"] == sync.CONFLICT
    monkeypatch.undo()
    git(main, "reset", "-q", "--hard", f"{to}~1")
    later = advance(main, OTHER)
    monkeypatch.setattr(subprocess, "Popen", Spy)
    assert go(dbp, g)["result"] == sync.TEST
    monkeypatch.undo()
    reads = {"check-ignore", "config", "diff", "hash-object", "ls-files", "ls-tree", "merge-base", "rev-list", "rev-parse", "show", "status", "symbolic-ref"}
    writes = set()
    for cwd, argv in seen:
        args = argv[1:]
        while args[0] == "-c" or args[0].startswith("--"):
            args = args[2 if args[0] == "-c" else 1:]
        if args[0] not in reads and args[:2] != ["worktree", "list"]:
            writes.add((cwd, *args) if args[0] == "merge" else (cwd, args[0]))
    at = path.resolve()
    assert writes == {(at, "add"), (at, "commit"), (at, "merge", "--abort"),
                      *((at, "merge", "--no-ff", "-m", f"merge: 同步 main {c[:12]} (T-001)", c) for c in (to, later))}


def test_git_commands_in_source():
    """sync.py 源码里交给 git 的全部命令；写操作只经过 commit._git，而且都交给任务目录的 at。"""
    source = Path(sync.__file__).read_text(encoding="utf-8")
    reads, writes = set(), set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call) and getattr(node.func, "attr", "") in ("_run", "_text"):
            reads.add(node.args[0].value)
        elif isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "_git":
            assert node.args[0].id == "at"
            writes.add(tuple(a.value if isinstance(a, ast.Constant) else f"<{type(a).__name__}>" for a in node.args[1].elts))
    allowed = {("merge", "--no-ff", "-m", "<JoinedStr>", "<Name>"), ("merge", "--ff-only", "<Name>"), ("merge", "--abort")}
    assert writes == allowed  # --ff-only 只用于「同步规则」（T-113，test_sync_rules.py）
    assert reads == {"diff", "ls-files", "merge-base", "rev-list", "status"}
    assert "subprocess" not in source and "--no-verify" not in source and "--force" not in source


def test_line_budget_and_spec():
    """CONFIRMED.md「G5 预算调整」：sync.py 不超过 320 行，单独计算；db.py 见 test_task_dir.py。"""
    assert len(Path(sync.__file__).read_text(encoding="utf-8").splitlines()) <= 320
    assert "- sync.py：" in (ROOT / "SPEC.md").read_text(encoding="utf-8")
