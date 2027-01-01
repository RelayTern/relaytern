"""T-101：任务目录和体检目录的建立、清理，以及任务库的 task_git 表。仓库和独立目录都在 tmp_path 里。"""

import ast
import os
import re
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from nexus import commit, worktree
from nexus import db as nx
from nexus.db import NexusError
from nexus.gitops import Git

from .conftest import commit_all, empty_repo, first_line, git, init_repo

windows = pytest.mark.skipif(os.name != "nt", reason="只有 Windows 会因为被占用而删不掉")
CLEANED = {"status": "已清理", "reason": None, "branch_kept": None}
BRANCH = "task/T-001"


@pytest.fixture
def main(repo) -> Path:
    git(repo, "branch", "-M", "main")
    return repo


@pytest.fixture
def g(main) -> Git:
    return Git(main)


@pytest.fixture
def tid(dbp) -> int:
    return nx.create_task(dbp, "任务", "规格")


@pytest.fixture
def root(main) -> Path:
    return main.with_name(main.name + "-wt")


def state(repo: Path) -> dict:
    """主目录的 git status、全部引用、登记和工作区文件内容。"""
    files = {p.relative_to(repo).as_posix(): p.read_bytes() for p in repo.rglob("*") if p.is_file() and ".git" not in p.relative_to(repo).parts}
    return {"status": git(repo, "status", "--porcelain", "--ignored"), "refs": git(repo, "for-each-ref"), "files": files,
            "head": (repo / ".git" / "HEAD").read_text(encoding="utf-8"), "worktrees": git(repo, "worktree", "list", "--porcelain")}


def link_dir(link: Path, target: Path) -> None:
    """目录联接（Windows，不需要管理员权限）或符号链接。"""
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def outside(tmp_path: Path) -> Path:
    folder = tmp_path / "outside"
    (folder / "deep").mkdir(parents=True)
    (folder / "deep" / "keep.txt").write_text("外面的文件", encoding="utf-8")
    return folder


def kept(folder: Path) -> bool:
    return (folder / "deep" / "keep.txt").read_text(encoding="utf-8") == "外面的文件"


class Busy:
    """占用 path：文件就打开它，目录就起一个以它为当前目录的进程。"""

    def __init__(self, path: Path):
        self.path = path

    def __enter__(self):
        if self.path.is_file():
            self.close = open(self.path, "rb").close
        else:
            p = subprocess.Popen([sys.executable, "-c", "import sys; print('ok', flush=True); sys.stdin.read()"], cwd=self.path,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE)
            first_line(p)
            self.close = lambda: p.communicate(timeout=30)

    def __exit__(self, *exc):
        self.close()


# ---------- 建立和清理 ----------


def test_task_dir_created_and_cleaned(main, g, dbp, tid, root):
    before, head = state(main), git(main, "rev-parse", "HEAD").strip()
    assert worktree.record(dbp, tid) is None  # 没有记录：在主目录里做
    row = worktree.create_task(dbp, g, "T-001")
    path = root / "T-001"
    assert row == worktree.record(dbp, tid)
    assert {k: v for k, v in row.items() if v is not None} == {
        "task_id": tid, "worktree": str(path), "branch": BRANCH, "target": "main", "sync_commit": head}
    assert (path / "app.py").read_bytes() == (main / "app.py").read_bytes()
    assert git(path, "symbolic-ref", "HEAD").strip() == f"refs/heads/{BRANCH}" and git(path, "rev-parse", "HEAD").strip() == head
    assert {k: v for k, v in state(main).items() if k in ("status", "files", "head")} == \
           {k: v for k, v in before.items() if k in ("status", "files", "head")}

    assert worktree.clean_task(dbp, g, tid) == CLEANED
    assert state(main) == before and not path.exists() and worktree.record(dbp, tid) is None
    assert worktree.create_task(dbp, g, tid) == row  # 清理之后可以重新建立


def test_check_dir_created_and_cleaned(main, g, root):
    git(main, "checkout", "-q", "-b", "elsewhere")  # 体检用现在的 HEAD，不要求在目标分支上
    (main / "uncommitted.txt").write_text("主目录里没提交的文件", encoding="utf-8")
    before, head = state(main), git(main, "rev-parse", "HEAD").strip()
    path = root / "_check"
    assert worktree.create_check(g) == {"worktree": str(path), "commit": head}
    assert git(path, "rev-parse", "HEAD").strip() == head and not (path / "uncommitted.txt").exists()
    assert git(path, "branch", "--show-current") == "" and state(main)["refs"] == before["refs"]

    (path / "app.py").write_text("测试改过的文件", encoding="utf-8")  # 只是副本：改过的、新增的、只读的都直接删
    (path / "out").mkdir()
    (path / "out" / "readonly.txt").write_text("x", encoding="utf-8")
    (path / "out" / "readonly.txt").chmod(stat.S_IREAD)
    assert worktree.clean_check(g) == CLEANED
    assert state(main) == before and not any(root.iterdir())
    assert worktree.clean_check(g) == CLEANED  # 没有体检目录时再清理一次也不出错


def test_project_checkout_may_be_passed_from_task_dir(main, g, dbp, tid, root):
    """传入任务目录的 Git 时，位置仍按主目录算。"""
    worktree.create_task(dbp, g, tid)
    assert worktree.create_check(Git(root / "T-001", main))["worktree"] == str(root / "_check")


# ---------- 拒绝建立 ----------


@pytest.mark.parametrize("kind", ["empty", "files", "file"])
@pytest.mark.parametrize("name", ["T-001", "_check"])
def test_existing_dir_refused(main, g, dbp, tid, root, name, kind):
    path = root / name
    root.mkdir()
    path.write_text("我的", encoding="utf-8") if kind == "file" else path.mkdir()
    if kind == "files":
        (path / "mine.txt").write_text("我的", encoding="utf-8")
    before = state(main)
    with pytest.raises(NexusError, match="已经存在.*没有覆盖"):
        worktree.create_check(g) if name == "_check" else worktree.create_task(dbp, g, tid)
    assert state(main) == before and worktree.record(dbp, tid) is None and [p.name for p in root.iterdir()] == [name]
    if kind == "files":
        assert (path / "mine.txt").read_text(encoding="utf-8") == "我的"


@pytest.mark.parametrize("branch", [BRANCH, "task/t-001", "task"])
def test_existing_branch_refused(main, g, dbp, tid, root, branch):
    git(main, "branch", branch)
    before = state(main)
    with pytest.raises(NexusError, match=f"分支 {branch} 已经存在，没有覆盖"):
        worktree.create_task(dbp, g, tid)
    assert state(main) == before and not root.exists() and worktree.record(dbp, tid) is None


@pytest.mark.parametrize("name", ["T-001", "_check"])
def test_dir_deleted_by_hand_but_still_registered(main, g, dbp, tid, root, name):
    import shutil
    before = state(main)
    create, clean = ((lambda: worktree.create_check(g), lambda: worktree.clean_check(g)) if name == "_check" else
                     (lambda: worktree.create_task(dbp, g, tid), lambda: worktree.clean_task(dbp, g, tid)))
    create()
    shutil.rmtree(root / name)
    if name == "T-001":
        with pytest.raises(NexusError, match="已经有独立目录的记录"):
            create()
        nx.set_task_git(dbp, tid, None)  # 记录也丢了：仍然能从 git 的登记看出来
        with pytest.raises(NexusError, match="目录已经没了，git 里还有它的登记"):
            create()
        head = git(main, "rev-parse", "HEAD").strip()
        nx.set_task_git(dbp, tid, (str(root / name), BRANCH, "main", head))
    else:
        with pytest.raises(NexusError, match="目录已经没了，git 里还有它的登记"):
            create()
    assert clean() == CLEANED and state(main) == before
    create()


def test_no_commit_refused(tmp_path, dbp, tid):
    repo = empty_repo(tmp_path / "fresh")
    for create in (lambda: worktree.create_check(Git(repo)), lambda: worktree.create_task(dbp, Git(repo), tid)):
        with pytest.raises(NexusError, match="至少一个 commit"):
            create()
    assert not (tmp_path / "fresh-wt").exists() and worktree.record(dbp, tid) is None


def test_not_repo_root_refused(main, g, dbp, tid, root, tmp_path):
    (main / "sub").mkdir()
    (tmp_path / "plain").mkdir()
    worktree.create_check(g)
    calls = (lambda x: worktree.create_check(x), lambda x: worktree.clean_check(x), lambda x: worktree.create_task(dbp, x, tid),
             lambda x: worktree.clean_task(dbp, x, tid))
    for folder, why in ((main / "sub", "不是仓库根目录"), (root / "_check", "不是仓库根目录"), (tmp_path / "plain", "git worktree list 失败")):
        for call in calls:  # 子目录、别的工作目录、不是仓库
            with pytest.raises(NexusError, match=why):
                call(Git(folder))
    assert not (main / "sub-wt").exists() and not (root / "_check-wt").exists() and (root / "_check" / "app.py").exists()


def test_wrong_branch_refused(main, g, dbp, tid, root):
    git(main, "checkout", "-q", "-b", "other")
    with pytest.raises(NexusError, match="不在目标分支 main 上"):
        worktree.create_task(dbp, g, tid)
    assert not root.exists() and worktree.record(dbp, tid) is None


@pytest.mark.host  # 三种位置都要建目录联接，沙箱里没有权限
@pytest.mark.parametrize("where", ["root", "path", "parent"])
@pytest.mark.parametrize("name", ["T-001", "_check"])
def test_position_through_link_refused(main, dbp, tid, root, tmp_path, name, where):
    far = outside(tmp_path)
    if where == "root":
        link_dir(root, far)
        link, repo = root, main
    elif where == "path":
        root.mkdir()
        link_dir(link := root / name, far)
        repo = main
    else:  # 主目录自己是经过链接打开的
        (tmp_path / "real").mkdir()
        init_repo(tmp_path / "real" / "repo")
        link_dir(link := tmp_path / "via", tmp_path / "real")
        repo = link / "repo"
    if name == "T-001":
        nx.set_task_git(dbp, tid, (str(repo.with_name("repo-wt") / name), BRANCH, "main", "0" * 40))
    before = state(main)
    for call in ((worktree.create_check, worktree.clean_check) if name == "_check" else
                 (lambda x: worktree.create_task(dbp, x, tid), lambda x: worktree.clean_task(dbp, x, tid))):
        with pytest.raises(NexusError, match=re.escape(f"{link} 是链接或目录联接")):
            call(Git(repo))
    assert state(main) == before and kept(far) and os.path.lexists(link) and [p.name for p in far.iterdir()] == ["deep"]


def test_unknown_task_refused(g, dbp, root):
    for call in (worktree.create_task, worktree.clean_task):
        with pytest.raises(NexusError, match="不存在"):
            call(dbp, g, 9)
        with pytest.raises(NexusError, match="无效"):
            call(dbp, g, "../x")
    assert not root.exists()


def test_failed_add_leaves_nothing(main, g, dbp, tid, root):
    """检出到一半失败：分支、登记、目录、记录都恢复原状。"""
    (main / ".gitattributes").write_text("*.py filter=broken\n", encoding="utf-8")
    commit_all(main, "attrs")
    git(main, "config", "filter.broken.smudge", "exit 1")
    git(main, "config", "filter.broken.required", "true")
    before = state(main)
    for create in (lambda: worktree.create_task(dbp, g, tid), lambda: worktree.create_check(g)):
        with pytest.raises(NexusError, match="没有建成") as e:
            create()
        assert "没有清掉" not in str(e.value)
        assert state(main) == before and worktree.record(dbp, tid) is None and not any(root.iterdir())


def test_shares_lock_with_commit_and_push(g, dbp, tid, root):
    calls = (lambda: worktree.create_check(g), lambda: worktree.clean_check(g), lambda: worktree.create_task(dbp, g, tid),
             lambda: worktree.clean_task(dbp, g, tid))
    with commit._lock:
        for call in calls:
            with pytest.raises(NexusError, match="正在进行"):
                call()
    assert not root.exists()
    for call in calls[:2]:
        call()
    assert not commit._lock.locked()


# ---------- 清理任务目录 ----------


def tracked(path: Path) -> None:
    (path / "app.py").write_text("print('改过')\n", encoding="utf-8")


def staged(path: Path) -> None:
    tracked(path)
    git(path, "add", "app.py")


def assume(path: Path) -> None:
    git(path, "update-index", "--assume-unchanged", "app.py")
    tracked(path)


def skip(path: Path) -> None:
    git(path, "update-index", "--skip-worktree", "app.py")
    tracked(path)


def untracked(path: Path) -> None:
    (path / "新 目录").mkdir()
    (path / "新 目录" / "a.txt").write_text("x", encoding="utf-8")


def nexus_file(path: Path) -> None:
    (path / ".nexus").mkdir()
    (path / ".nexus" / "note.md").write_text("x", encoding="utf-8")


@pytest.mark.parametrize("change, listed", [
    (tracked, "未提交 app.py"), (staged, "未提交 app.py"), (lambda p: (p / "app.py").unlink(), "未提交 app.py"),
    (untracked, "未跟踪 新 目录/a.txt"), (nexus_file, "未跟踪 .nexus/note.md"), (assume, "索引标记 app.py"), (skip, "索引标记 app.py"),
], ids=["tracked", "staged", "deleted", "untracked", "nexus", "assume-unchanged", "skip-worktree"])
def test_unsaved_task_dir_kept(main, g, dbp, tid, root, change, listed):
    git(main, "config", "status.showUntrackedFiles", "no")  # 用户的配置不能让未跟踪文件看不见
    worktree.create_task(dbp, g, tid)
    path = root / "T-001"
    change(path)
    files = {p: p.read_bytes() for p in path.rglob("*") if p.is_file()}
    before = state(main)
    with pytest.raises(NexusError, match="没有清理") as e:
        worktree.clean_task(dbp, g, tid)
    assert listed in str(e.value)
    assert state(main) == before and {p: p.read_bytes() for p in path.rglob("*") if p.is_file()} == files and worktree.record(dbp, tid)


def test_submodule_listed(main, g, dbp, tid, root):
    git(main, "update-index", "--add", "--cacheinfo", f"160000,{git(main, 'rev-parse', 'HEAD').strip()},lib")
    git(main, "commit", "-q", "-m", "submodule")
    worktree.create_task(dbp, g, tid)
    with pytest.raises(NexusError, match="子模块 lib"):
        worktree.clean_task(dbp, g, tid)
    assert (root / "T-001" / "app.py").exists()


@pytest.mark.host  # 要建目录联接，沙箱里没有权限
def test_only_ignored_files_cleaned(main, g, dbp, tid, root, tmp_path):
    (main / ".gitignore").write_text("ignored.log\n__pycache__/\nnode_modules\n", encoding="utf-8")
    commit_all(main, "ignore")
    before, far = state(main), outside(tmp_path)
    worktree.create_task(dbp, g, tid)
    path = root / "T-001"
    (path / "ignored.log").write_text("x", encoding="utf-8")
    (path / "__pycache__").mkdir()
    (path / "__pycache__" / "a.pyc").write_bytes(b"x")
    link_dir(path / "node_modules", far)  # 联接到共用的依赖目录：只删联接
    link_dir(path / "__pycache__" / "main", main)  # 联接到主目录：主目录不能受影响
    assert worktree.clean_task(dbp, g, tid) == CLEANED
    assert not path.exists() and kept(far) and state(main) == before


def test_unmerged_branch_kept_until_merged(main, g, dbp, tid, root):
    worktree.create_task(dbp, g, tid)
    path = root / "T-001"
    tracked(path)
    commit_all(path, "work")
    tip = git(path, "rev-parse", "HEAD").strip()
    r = worktree.clean_task(dbp, g, tid)
    assert r["status"] == "已清理" and f"分支 {BRANCH} 没有删" in r["branch_kept"] and "还没合并" in r["branch_kept"]
    assert not path.exists() and git(main, "rev-parse", BRANCH).strip() == tip and worktree.record(dbp, tid)
    git(main, "merge", "-q", "--ff-only", BRANCH)
    assert worktree.clean_task(dbp, g, tid) == CLEANED  # 合并后再清理一次
    assert git(main, "branch", "--list", "task/*") == "" and worktree.record(dbp, tid) is None


def test_task_dir_on_other_head_kept(main, g, dbp, tid, root):
    """游离的 HEAD 上可能有没有分支指着的提交。"""
    worktree.create_task(dbp, g, tid)
    git(root / "T-001", "checkout", "-q", "--detach")
    with pytest.raises(NexusError, match="不在分支 task/T-001 上"):
        worktree.clean_task(dbp, g, tid)
    assert (root / "T-001" / "app.py").exists()


def test_record_pointing_elsewhere_refused(main, g, dbp, tid, root):
    worktree.create_task(dbp, g, tid)
    head = git(main, "rev-parse", "HEAD").strip()
    for row in ((str(main), BRANCH, "main", head), (str(root / "T-001"), "main", "main", head)):
        nx.set_task_git(dbp, tid, None)
        nx.set_task_git(dbp, tid, row)
        with pytest.raises(NexusError, match="没有清理"):
            worktree.clean_task(dbp, g, tid)
    nx.set_task_git(dbp, tid, None)
    with pytest.raises(NexusError, match="没有独立目录的记录"):
        worktree.clean_task(dbp, g, tid)
    assert (main / "app.py").exists() and (root / "T-001" / "app.py").exists()


# ---------- 清理体检目录 ----------


@pytest.mark.host  # 要建目录联接，沙箱里没有权限
def test_links_in_check_dir_not_followed(main, g, root, tmp_path):
    before, far = state(main), outside(tmp_path)
    worktree.create_check(g)
    path = root / "_check"
    (path / "sub").mkdir()
    link_dir(path / "direct", far)
    link_dir(path / "sub" / "nested", far)
    link_dir(path / "sub" / "main", main)
    try:
        (path / "file-link").symlink_to(far / "deep" / "keep.txt")
        (path / "dir-link").symlink_to(far, target_is_directory=True)
    except OSError:
        pass  # Windows 上没有权限建符号链接：目录联接已经验证过
    assert worktree.clean_check(g) == CLEANED
    assert not path.exists() and kept(far) and state(main) == before


@pytest.mark.parametrize("how", ["no-mark", "other-mark", "on-branch", "replaced", "plain-dir"])
def test_only_own_check_dir_cleaned(main, g, root, how):
    path, mark = root / "_check", root / "_check.nexus"
    if how == "plain-dir":  # 只有同名目录，没有登记
        path.mkdir(parents=True)
        (path / "app.py").write_text("我的", encoding="utf-8")
        mark.write_text(str(path), encoding="utf-8")
    else:
        worktree.create_check(g)
    if how == "no-mark":  # 人自己用 git worktree add 建的
        mark.unlink()
    elif how == "other-mark":
        mark.write_text(str(main), encoding="utf-8")
    elif how == "on-branch":
        git(path, "checkout", "-q", "-b", "mine")
    elif how == "replaced":  # 登记还在，目录换成了另一个仓库
        path.rename(root / "moved")
        init_repo(path)
    with pytest.raises(NexusError, match="没有清理；请人工"):
        worktree.clean_check(g)
    assert (path / "app.py").exists()


def test_half_deleted_check_dir_can_be_cleaned(main, g, root):
    before = state(main)
    worktree.create_check(g)
    (root / "_check" / ".git").unlink()
    assert worktree.clean_check(g) == CLEANED and state(main) == before


# ---------- 被占用 ----------


@windows
@pytest.mark.parametrize("where", ["app.py", ".", "logs"])
@pytest.mark.parametrize("name", ["T-001", "_check"])
def test_busy_dir_pending_then_cleaned(main, g, dbp, tid, root, name, where):
    (main / ".gitignore").write_text("logs/\n", encoding="utf-8")
    commit_all(main, "ignore")
    before = state(main)
    worktree.create_check(g) if name == "_check" else worktree.create_task(dbp, g, tid)
    clean = (lambda: worktree.clean_check(g)) if name == "_check" else (lambda: worktree.clean_task(dbp, g, tid))
    path = root / name
    (path / "logs").mkdir()
    (path / "logs" / "run.log").write_text("x", encoding="utf-8")
    with Busy(path / where):
        for _ in range(2):  # 还占用着时再试，结果一样
            r = clean()
            assert r["status"] == "待清理" and "被占用" in r["reason"] and r["branch_kept"] is None
            assert path.exists() and name in git(main, "worktree", "list", "--porcelain")
        if name == "T-001":  # 一个文件都没删，分支和记录也在
            assert (path / "app.py").exists() and (path / "logs" / "run.log").exists()
            assert worktree.record(dbp, tid) and git(main, "branch", "--list", BRANCH)
    assert clean() == CLEANED
    assert state(main) == before and not any(root.iterdir())


def test_interrupted_probe_recovered(main, g, dbp, tid, root):
    """试改名之后没能改回来（例如断电）：下次清理先改回来。"""
    before = state(main)
    worktree.create_task(dbp, g, tid)
    (root / "T-001").rename(root / "T-001.nexus")
    assert worktree.clean_task(dbp, g, tid) == CLEANED
    assert state(main) == before and not any(root.iterdir())


# ---------- hooks 和 git 命令 ----------


@pytest.mark.host  # 对照部分要让 git 真的运行钩子，沙箱里启动不了 sh
def test_hooks_never_run(main, g, dbp, tid, root, tmp_path):
    ran = tmp_path / "ran"
    line = f"echo ran >> '{ran.as_posix()}'"
    for name in ("post-checkout", "reference-transaction"):
        hook = main / ".git" / "hooks" / name
        hook.parent.mkdir(exist_ok=True)
        hook.write_text(f"#!/bin/sh\n{line}\n", encoding="utf-8", newline="\n")
        hook.chmod(0o755)
        for key in (f"conf-{name}", f"a=b.{name}"):  # git 2.54 起可以写在配置里，core.hooksPath 关不掉
            git(main, "config", f"hook.{key}.event", name)
            git(main, "config", f"hook.{key}.command", line)
    git(main, "worktree", "add", "-q", "--detach", str(tmp_path / "plain"))
    assert ran.exists()  # 对照：直接用 git 会运行
    ran.unlink()
    worktree.create_task(dbp, g, tid)
    worktree.create_check(g)
    assert worktree.clean_check(g) == CLEANED and worktree.clean_task(dbp, g, tid) == CLEANED
    assert not ran.exists()


# CONFIRMED.md「任务独立目录 G3」允许的四种写操作
ALLOWED = {("worktree", "add", "--detach", "<路径>", "<提交号>"), ("worktree", "add", "-b", "<分支>", "<路径>", "<提交号>"),
           ("worktree", "remove", "<路径>"), ("branch", "-d", "<分支>")}
READ_ONLY = {"config", "for-each-ref", "ls-files", "ls-tree", "rev-parse", "show", "status", "symbolic-ref"}


def test_git_commands_match_ruling(main, g, dbp, tid, root, monkeypatch):
    head, seen, popen = git(main, "rev-parse", "HEAD").strip(), [], subprocess.Popen

    class Spy(popen):
        def __init__(self, args, *rest, **kw):
            seen.append(list(args))
            super().__init__(args, *rest, **kw)

    monkeypatch.setattr(subprocess, "Popen", Spy)
    worktree.create_task(dbp, g, tid)
    worktree.create_check(g)
    worktree.clean_check(g)
    worktree.clean_task(dbp, g, tid)
    monkeypatch.undo()
    names = {str(root / "T-001"): "<路径>", str(root / "_check"): "<路径>", head: "<提交号>", BRANCH: "<分支>"}
    writes = set()
    for argv in seen:
        assert Path(argv[0]).is_absolute() and "core.hooksPath=/dev/null" in argv
        assert not {"--force", "-f", "-D"} & set(argv)
        args = argv[1:]
        while args[0] == "-c" or args[0].startswith("--config-env="):
            args = args[2 if args[0] == "-c" else 1:]
        if args[0] in READ_ONLY or args[:2] == ["worktree", "list"]:
            continue
        writes.add(tuple(names.get(a, a) for a in args))
    assert writes == ALLOWED


def test_git_commands_in_source():
    """源码里交给 git 的命令只有这些；写操作只经过 write()。"""
    tree, reads, writes = ast.parse(Path(worktree.__file__).read_text(encoding="utf-8")), set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "attr", "") in ("_run", "_text", "write"):
            args = [a.value if isinstance(a, ast.Constant) else ast.unparse(a) for a in node.args]
            (writes if node.func.attr == "write" else reads).add(tuple(args[:2]))
    assert writes == {("worktree", "add"), ("worktree", "remove"), ("branch", "-d")}
    assert reads - {("*args",), ("*ask",)} == {("config", "--null"), ("rev-parse", "--symbolic-full-name"), ("worktree", "list"), ("status", "--porcelain=v1"), ("ls-files", "-z"),
                                              ("for-each-ref", "--format=%(refname:lstrip=2)"), ("for-each-ref", "f'refs/heads/{branch}'")}


def test_line_budget():
    assert len(Path(worktree.__file__).read_text(encoding="utf-8").splitlines()) <= 285  # CONFIRMED.md「同步目标分支 G5」


# ---------- 任务库 ----------


def test_old_db_gets_task_git_without_losing_data(tmp_path):
    path = tmp_path / "old.db"
    old = re.sub(r"CREATE TABLE IF NOT EXISTS task_git\(.*?\n\);\n", "", nx.SCHEMA, flags=re.S)
    assert "task_git" not in old and "waiting" in old
    conn = sqlite3.connect(path)
    conn.executescript(old)
    conn.close()
    first = nx.create_task(path, "旧任务", "旧规格")
    nx.create_batch(path, {"a": ("前置", "规格", []), "b": ("后续", "规格", ["a"])})
    nx.set_agent_limit(path, "codex", None, "备注")
    with nx._tx(path) as conn:
        nx._note(conn, first, "claude", "note", "旧笔记")

    def dump():
        conn = sqlite3.connect(path)
        try:
            return {t: (conn.execute(f"PRAGMA table_info({t})").fetchall(), conn.execute(f"SELECT * FROM {t}").fetchall())
                    for t in ("tasks", "notes", "events", "agents", "waiting")}
        finally:
            conn.close()

    before = dump()
    nx.init_db(path)
    nx.init_db(path)  # 再次打开不报错
    assert dump() == before and worktree.record(path, first) is None
    conn = sqlite3.connect(path)
    columns = [r[1] for r in conn.execute("PRAGMA table_info(task_git)")]
    conn.close()
    assert columns == ["task_id", "worktree", "branch", "target", "sync_commit", "ready_commit", "repo", "issue", "pr",
                       "remote_branch", "pushed_head", "pr_seen"]
    nx.set_task_git(path, first, ("p", "b", "main", "c"))
    assert worktree.record(path, first)["sync_commit"] == "c" and dump() == before
