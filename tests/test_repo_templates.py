"""T-097 测试仓库从模板复制（conftest.py 的 copied / init_repo）：各份互不影响，模板不变，用完清理。"""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from nexus import db as nx
from nexus import exe, integrity, merge, worktree
from nexus.gitops import Git

from . import conftest, test_merge
from .conftest import commit_all, copied, git, init_repo, template, template_home, with_task
from .test_auto import auto_repo, first_repo
from .test_security import security_repo


def files(root: Path) -> dict[str, bytes | None]:
    """root 里（包括 .git）的全部目录和文件内容。"""
    return {p.relative_to(root).as_posix(): p.read_bytes() if p.is_file() else None for p in root.rglob("*")}


def but_index(found: dict) -> dict:
    """去掉索引：里面有文件的创建时间，各份本来就不同（内容用 git status 核对）。"""
    return {name: data for name, data in found.items() if name != ".git/index"}


@pytest.mark.parametrize("build", [conftest._init_repo, auto_repo, first_repo, security_repo])
def test_changing_one_copy_leaves_the_other_and_the_template_alone(tmp_path, build):
    a, b = copied(tmp_path / "a", build), copied(tmp_path / "b", build)
    model = template(build)
    before, clean = files(model), files(b)
    assert but_index(files(a)) == but_index(clean) and git(a, "status", "--porcelain") == ""
    start = git(a, "rev-parse", "HEAD")
    for path in [p for p in a.rglob("*") if p.is_file() and ".git" not in p.relative_to(a).parts]:
        with path.open("a", encoding="utf-8") as f:  # 就地追加：如果是硬链接，另一份也会跟着变
            f.write("# 改了\n")
    for name in ("config", "info/exclude"):
        with (a / ".git" / name).open("a", encoding="utf-8") as f:
            f.write("# 改了\n")
    (a / ".git" / "hooks" / "pre-commit").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    (a / "new.txt").write_text("new\n", encoding="utf-8")
    git(a, "config", "user.name", "Someone Else")
    commit_all(a, "only in a")
    git(a, "branch", "other")
    assert git(a, "rev-parse", "HEAD") != start
    assert files(b) == clean and files(model) == before
    assert git(b, "status", "--porcelain") == "" and git(b, "rev-parse", "HEAD") == start
    assert git(b, "config", "user.name").strip() == "Nexus Test" and git(b, "branch", "--list", "other") == ""
    c = copied(tmp_path / "c", build)
    assert but_index(files(c)) == but_index(clean) and git(c, "status", "--porcelain") == ""  # 之后再复制的也是原样


def test_git_status_does_not_change_the_index_of_a_copy(tmp_path):
    """复制之后索引已经刷新好：git status 不会改它的内容，检查「没有副作用」的测试才不会误报。
    不比修改时间：文件和索引在同一秒内写成时，git 总会照原样重写一遍，与是不是复制的无关。"""
    repo = init_repo(tmp_path / "repo")
    index = repo / ".git" / "index"
    before = index.read_bytes()
    assert git(repo, "status", "--porcelain") == "" and index.read_bytes() == before


def test_copy_equals_a_repo_built_from_scratch(tmp_path):
    """复制的仓库和直接用 git 建的一样：配置、文件、提交内容；只少了示例 hooks，hooks 目录还在。"""
    copy, scratch = init_repo(tmp_path / "copy"), tmp_path / "scratch"
    scratch.mkdir()
    conftest._init_repo(scratch)
    for args in (("config", "--local", "--list"), ("ls-tree", "-r", "HEAD"), ("log", "--format=%an %ae %s"), ("status", "--porcelain"),
                 ("symbolic-ref", "HEAD")):
        assert git(copy, *args) == git(scratch, *args), args
    assert git(copy, "fsck", "--strict") == ""
    assert list((copy / ".git" / "hooks").iterdir()) == []
    assert files(copy).keys() - {p for p in files(copy) if "/objects/" in p} <= files(scratch).keys()


def test_copied_task_equals_one_made_step_by_step(tmp_path):
    """T-116：从模板复制的任务（有任务目录、已评审通过）和一步步真的做出来的一样，能照常合并；各份互不影响。"""
    main_repo, build = test_merge.main_repo, test_merge.approved_task

    def look(folder: Path) -> dict:
        """git 登记、分支、改动、任务库。提交号和时间各份不同，换成固定的字。"""
        main, path, dbp = folder / "repo", folder / "repo-wt" / "T-001", folder / "nexus.db"
        assert worktree.git_for(dbp, Git(main), 1).project == path
        assert integrity.drift(Git(path), nx.task_detail(dbp, 1)["task"]["approve_manifest"]) == []
        found = [git(main, "worktree", "list", "--porcelain"), git(main, "branch", "-vv"), git(path, "status", "--porcelain", "--ignored"),
                 git(path, "diff"), (path / ".nexus" / "tasks" / "T-001.md").read_text(encoding="utf-8"),
                 json.dumps([nx.task_detail(dbp, 1), worktree.record(dbp, 1)], ensure_ascii=False)]
        text = "\n".join(found).replace(json.dumps(str(folder))[1:-1], "<目录>").replace(folder.as_posix(), "<目录>")
        return re.sub(r"\d{4}-\d\d-\d\dT[\d:]+\+00:00", "<时间>", text.replace(git(main, "rev-parse", "HEAD").strip(), "<提交>")
                      .replace(git(main, "rev-parse", "HEAD")[:12], "<提交>").replace(git(main, "rev-parse", "--short", "HEAD").strip(), "<提交>"))

    scratch, copies = tmp_path / "scratch", [tmp_path / "a", tmp_path / "b"]
    scratch.mkdir()
    build(scratch)
    for folder in copies:
        nx.init_db(folder / "nexus.db")
        with_task(copied(folder / "repo", main_repo), folder / "nexus.db", build)
    assert look(copies[0]) == look(copies[1]) == look(scratch)
    model, one, two = template(build), *copies
    before, clean = files(model), files(two)
    assert merge.commit_done(one / "nexus.db", Git(one / "repo"), 1, "feat: 任务", True)["task"]["status"] == "done"
    assert not (one / "repo-wt" / "T-001").exists() and files(model) == before and files(two) == clean
    git(two / "repo", "commit", "-q", "--allow-empty", "-m", "x")
    with pytest.raises(AssertionError, match="main 已经有新提交"):  # 模板里的任务是从原来的提交做起的，不能硬套上去
        with_task(two / "repo", two / "nexus.db", build)


def test_launcher_is_replaced_by_the_real_git(tmp_path):
    """T-116：只有 Git for Windows 的启动器才换；已经是真正的 git、别的系统、旁边没有真正的 git 时不动。"""
    home = tmp_path / "Git"
    real, tools = home / "mingw64" / "bin", home / "usr" / "bin"
    for file in (real / "git.exe", tools / "sh.exe"):
        assert conftest.without_launcher("原来的", str(home / "cmd" / "git.exe")) == "原来的"  # 还不齐
        file.parent.mkdir(parents=True)
        file.touch()
    for name in ("cmd/git.exe", "bin/git.EXE"):
        assert conftest.without_launcher("原来的", str(home / name)) == os.pathsep.join([str(real), "原来的", str(tools)])
    for found in (None, str(real / "git.exe"), "/usr/bin/git", str(home / "cmd" / "git.cmd")):
        assert conftest.without_launcher("原来的", found) == "原来的"


@pytest.mark.host  # 要让 git 真的运行钩子，沙箱里启动不了 sh
@pytest.mark.skipif(os.name != "nt", reason="只有 Git for Windows 有启动器")
def test_hooks_still_run_without_the_launcher(tmp_path, monkeypatch):
    """T-116：PATH 里原来只有 Git\\cmd（从资源管理器启动看板时就是这样）时，仓库钩子和里面的 grep、rm 照样能运行。"""
    needed = ("cmd/git.exe", "mingw64/bin/git.exe", "usr/bin/sh.exe")  # 和 without_launcher 的条件一致：缺一个它就不换
    home = next((p for p in Path(shutil.which("git")).parents if all((p / x).is_file() for x in needed)), None)
    if not home:
        pytest.skip("不是 Git for Windows 的装法")
    repo = init_repo(tmp_path / "repo")
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\necho x > made.txt\ngrep -q x made.txt && rm made.txt && echo HOOK-RAN\nexit 1\n", encoding="utf-8", newline="\n")
    bare = os.pathsep.join([str(home / "cmd"), os.path.expandvars(r"%SystemRoot%\System32")])
    monkeypatch.setenv("PATH", conftest.without_launcher(bare, str(home / "cmd" / "git.exe")))
    assert Path(exe.git()) == home / "mingw64" / "bin" / "git.exe"
    p = subprocess.run([exe.git(), "commit", "--allow-empty", "-m", "x"], cwd=repo, capture_output=True, text=True, timeout=30)
    assert p.returncode == 1 and "HOOK-RAN" in p.stdout + p.stderr and not (repo / "made.txt").exists(), p.stderr


def test_folder_with_files_is_built_in_place(tmp_path):
    """目标目录里已经有文件：不复制，在那里直接建，原有文件进第一个提交；模板里没有它。"""
    before = files(template(conftest._init_repo))
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "mine.txt").write_text("mine\n", encoding="utf-8")
    assert init_repo(repo) == repo
    assert git(repo, "ls-files").split() == [".gitignore", "app.py", "mine.txt"]
    assert git(repo, "log", "--format=%s").split() == ["init"] and git(repo, "status", "--porcelain") == ""
    assert files(template(conftest._init_repo)) == before and "mine.txt" not in files(init_repo(tmp_path / "next"))


def test_template_is_built_once_and_removed_at_the_end(tmp_path):
    built = []

    def build(repo: Path) -> None:
        built.append(repo)
        init_repo(repo)

    outer = template(conftest._init_repo)
    with template_home(tmp_path) as home:
        repos = [copied(tmp_path / name, build) for name in ("a", "b", "c")]
        assert len(built) == 1 and built[0].parent == home and outer.parent != home
    assert not home.exists() and outer.is_dir() and template(conftest._init_repo) == outer
    assert all(git(repo, "status", "--porcelain") == "" for repo in repos)  # 复制出来的不依赖模板


def test_failed_build_is_not_reused(tmp_path):
    def build(repo: Path) -> None:
        (repo / "half.txt").write_bytes(b"half\n")
        if not (tmp_path / "ok").exists():
            raise RuntimeError("建到一半")

    with template_home(tmp_path):
        with pytest.raises(RuntimeError, match="建到一半"):
            copied(tmp_path / "a", build)
        assert not (tmp_path / "a").exists()
        (tmp_path / "ok").touch()
        assert files(copied(tmp_path / "a", build)) == {"half.txt": b"half\n"}
