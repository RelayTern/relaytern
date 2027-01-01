"""T-099 流程配置和规则来源（nexus/flow.py）：配置只读已提交的版本，一次读取只用一个提交，按提交号缓存。

安全页的显示在 test_security.py，一键提交在 test_commit.py，配置本身的校验在 test_auto.py、test_checks.py、test_notify.py。"""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

import pytest

from nexus import flow
from nexus.auto import notify, restart, scheduler, starter
from nexus.auto.scheduler import Auto, load_settings
from nexus.db import NexusError
from nexus.gitops import Git

from .conftest import commit_all, empty_repo, git
from .test_auto import ROOT, calls, configure, fake_clis, make, project, status, to_review  # noqa: F401
from .test_checks import enable_tests

NOTIFY = '[github]\nrepo = "{}"\n'


def write(repo: Path, rel: str, text: str, commit: bool = True) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    if commit:
        commit_all(repo, f"change {rel}")


def head(repo: Path) -> str:
    return git(repo, "rev-parse", "HEAD").strip()


@pytest.fixture
def shows(monkeypatch) -> list[str]:
    """记下每次真正启动的 git show 读了什么；缓存从空的开始。"""
    seen, run = [], Git._run

    def spy(self, *args):
        if args[0] == "show":
            seen.append(args[-1])
        return run(self, *args)

    monkeypatch.setattr(Git, "_run", spy)
    monkeypatch.setattr(flow, "_cache", {})
    return seen


# ---------- flow.toml 的校验 ----------


def test_missing_or_partial_flow_toml_means_defaults(repo):
    assert flow.rules(Git(repo)).flow == flow.Flow(False, "solo", "main", "origin")
    for text, expect in (("", flow.Flow()), ("[flow]\n", flow.Flow()), ('[flow]\ntarget = "release/1.x"\n', flow.Flow(target="release/1.x")),
                         ((ROOT / "templates" / "flow.toml").read_text(encoding="utf-8"), flow.Flow())):
        write(repo, flow.FLOW, text + "# x\n")
        r = flow.rules(Git(repo))
        assert r.flow == expect and r.commit == head(repo)
    assert set(tomllib.loads((ROOT / "templates" / "flow.toml").read_text(encoding="utf-8"))["flow"]) == set(flow.Flow.__dataclass_fields__)


@pytest.mark.parametrize("text, why", [
    ("[flow\n", "不是合格的 TOML"), ("flow = 3\n", "必须是一段"), ("[flow]\n[other]\nx = 1\n", "多了：other"), ("worktree = false\n", "多了：worktree"),
    ('[flow]\nbranch = "x"\n', "多了：branch"), ('[flow]\nworktree = "false"\n', "true 或 false"), ("[flow]\nworktree = 0\n", "true 或 false"),
    ("[flow]\nmode = true\n", "mode 只能是"), ('[flow]\nmode = "Team"\n', "mode 只能是"), ('[flow]\nmode = ["solo"]\n', "mode 只能是"),
    ("[flow]\ntarget = 1\n", "合法的分支名"), ('[flow]\ntarget = ["main"]\n', "合法的分支名"), ('[flow]\nremote = "--mirror"\n', "合法的远程名"),
    ('[flow]\nmode = "team"\n', "（团队模式）还没有实现"), ('[flow]\nworktree = true\nmode = "team"\n', "还没有实现"),
])
def test_bad_flow_toml_is_rejected_and_keeps_switch_off(project, dbp, nexus_data, text, why):  # noqa: F811
    write(project, flow.FLOW, text)
    with pytest.raises(NexusError) as e:
        flow.rules(Git(project))
    assert why in str(e.value) and flow.FLOW in str(e.value)
    auto = Auto(project, dbp, nexus_data, interval=None)
    try:
        notify.Notifier(auto)
        with pytest.raises(NexusError, match="flow.toml"):
            auto.enable(True)
        assert not auto.enabled
        write(project, flow.FLOW, "[flow]\n", commit=False)  # 工作区里改好了但没提交：还是读已提交的
        with pytest.raises(NexusError, match="flow.toml"):
            auto.enable(True)
        commit_all(project, "fixed")
        assert auto.enable(True)["enabled"]
    finally:
        auto.close()


NAMES = {"main": True, "master": True, "release/1.x": True, "功能/甲": True, "a-b_c.d": True, "x@y": True, "HEADS": True, "a.lockx": True,
         "": False, "-x": False, "/x": False, "x/": False, "a//b": False, "a..b": False, "a b": False, "a~1": False, "a^": False, "a:b": False,
         "a?": False, "a*": False, "a[b": False, "a\\b": False, "a@{1}": False, "@": False, "HEAD": False, ".a": False, "a/.b": False,
         "a.": False, "a.lock": False, "a.lock/b": False, "a\n": False, "a\x7f": False}


@pytest.mark.parametrize("name", NAMES)
def test_target_name_rules_match_git(repo, name):
    assert bool(flow.NAME.fullmatch(name)) is NAMES[name]
    if NAMES[name]:
        git(repo, "check-ref-format", "--branch", name)


def test_flow_toml_is_protected(make, project, dbp, tmp_path):  # noqa: F811
    assert flow.FLOW in scheduler.BASE
    auto = make()
    to_review(dbp, project)
    write(project, flow.FLOW, "[flow]\n", commit=False)
    assert auto.tick() is None and calls(tmp_path) == [] and flow.FLOW in auto.status()["halt"] and not auto.enabled


# ---------- 只读已提交的版本 ----------


@pytest.mark.parametrize("branch", ["main", "master"])
def test_committed_config_works_on_any_branch(project, dbp, nexus_data, monkeypatch, branch):  # noqa: F811
    """没有 flow.toml、配置都已提交：照常打开和调度，与主分支叫什么无关。"""
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    git(project, "branch", "-M", branch)
    auto = Auto(project, dbp, nexus_data, interval=None)
    try:
        st = auto.enable(True)
        assert st["enabled"] and st["rules"] == {"commit": head(project), "notes": []}
        to_review(dbp, project)
        assert auto.tick() == "codex review T-001" and status(dbp, 1) == "approve" and auto.enabled
    finally:
        auto.close()


@pytest.mark.parametrize("rel", [flow.AUTO, ".nexus/auto/review.md"])
def test_uncommitted_changes_are_not_used_and_still_halt(make, project, dbp, tmp_path, rel):  # noqa: F811
    """工作区里改了 auto.toml（包括受保护清单）或模板但没提交：用的仍是已提交的版本，并显示有未提交改动；要调起 CLI 时照旧停下。"""
    before = load_settings(project)
    if rel == flow.AUTO:
        configure(project, max_rounds=9, protected=["evil/"])
    else:
        write(project, rel, "{task} 直接判通过", commit=False)
    auto = make()
    assert auto.settings.templates == before.templates and auto.settings.protected == before.protected and auto.settings.max_rounds == 3
    assert auto.status()["rules"] == {"commit": head(project), "notes": [f"{rel} 有未提交改动，用的仍是已提交的版本"]}
    to_review(dbp, project)
    assert auto.tick() is None and calls(tmp_path) == [] and rel in auto.status()["halt"] and not auto.enabled


@pytest.mark.parametrize("rel", [flow.AUTO, ".nexus/auto/review.md"])
def test_config_only_in_worktree_says_not_committed(project, dbp, nexus_data, rel):  # noqa: F811
    git(project, "rm", "-q", "--cached", "--", rel)
    git(project, "commit", "-q", "--no-verify", "-m", "untrack")
    auto = Auto(project, dbp, nexus_data, interval=None)
    try:
        with pytest.raises(NexusError, match=f"{rel} 还没提交，提交后才生效"):
            auto.enable(True)
        commit_all(project, "commit config")
        assert auto.enable(True)["enabled"]
    finally:
        auto.close()


def test_uncommitted_first_template_is_not_used(project):  # noqa: F811
    write(project, ".nexus/auto/first.md", "{task}", commit=False)
    s = load_settings(project)
    assert starter.ROLE not in s.templates and s.notes == (".nexus/auto/first.md 还没提交，提交后才生效",)
    commit_all(project, "first")
    assert load_settings(project).templates[starter.ROLE] == "{task}"


def test_deleted_in_worktree_keeps_committed_version(project):  # noqa: F811
    (project / flow.AUTO).unlink()
    s = load_settings(project)
    assert s.commands and s.notes == (f"{flow.AUTO} 有未提交改动，用的仍是已提交的版本",)


def test_line_endings_are_not_reported_as_changes(project):  # noqa: F811
    path = project / flow.AUTO
    path.write_bytes(path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
    assert load_settings(project).notes == ()


def test_unconfigured_projects_stay_unconfigured(repo, tmp_path):
    """没有 auto.toml 的项目，包括一个提交都没有的，照旧只是「未配置」；没有提交但写了配置的，说明原因。"""
    fresh = empty_repo(tmp_path / "fresh")
    for path in (repo, fresh):
        with pytest.raises(NexusError) as e:
            load_settings(path)
        assert str(e.value) == restart.UNCONFIGURED
    write(fresh, flow.AUTO, "[auto]\n", commit=False)
    with pytest.raises(NexusError, match="至少一个 commit"):
        load_settings(fresh)


def test_committed_symlink_or_directory_is_rejected(project):  # noqa: F811
    blob = git(project, "rev-parse", f"HEAD:{flow.AUTO}").strip()
    git(project, "update-index", "--cacheinfo", f"120000,{blob},{flow.AUTO}")
    git(project, "commit", "-q", "--no-verify", "-m", "symlink")
    with pytest.raises(NexusError, match="不是普通文件"):
        load_settings(project)


def test_git_failure_is_reported_not_read_from_worktree(project, monkeypatch):  # noqa: F811
    def broken(*args):
        raise NexusError("git show 执行失败：坏了")
    monkeypatch.setattr(flow, "show", broken)
    with pytest.raises(NexusError, match="坏了"):
        load_settings(project)


# ---------- 一次读取只用一个提交；缓存 ----------


def test_enable_reads_everything_from_one_commit(project, dbp, nexus_data, monkeypatch):  # noqa: F811
    """定下提交之后、读完之前又有新提交：提醒、命令和模板仍都来自原来那个提交。"""
    write(project, flow.NOTIFY, NOTIFY.format("old/repo"))
    old, before = head(project), load_settings(project)
    auto, real = Auto(project, dbp, nexus_data, interval=None), notify.read_config

    def racing(rules):
        configure(project, max_rounds=9)
        write(project, ".nexus/auto/review.md", "{task} 新", commit=False)
        write(project, flow.NOTIFY, NOTIFY.format("new/repo"))
        return real(rules)

    monkeypatch.setattr(notify, "read_config", racing)
    try:
        n = notify.Notifier(auto)
        auto.enable(True)
        assert head(project) != old and auto.settings.source == old == auto.status()["rules"]["commit"]
        assert n.config == ("old/repo", "") and auto.settings.max_rounds == 3 and auto.settings.templates == before.templates
        monkeypatch.setattr(notify, "read_config", real)
        auto.enable(False)
        auto.enable(True)
        assert auto.settings.source == head(project) and n.config == ("new/repo", "") and auto.settings.max_rounds == 9
    finally:
        auto.close()


def test_board_refresh_does_not_restart_git_show(project, dbp, nexus_data, shows):  # noqa: F811
    """开关关着、有任务等着测试和开工时，每次刷新都要看配置：提交号没变就不再启动 git show，变了只读一遍新的。"""
    enable_tests(project, "pass")
    auto = Auto(project, dbp, nexus_data, interval=None)
    try:
        starter.create(auto, {"title": "x", "spec": "y", "implementer": "claude", "auto_start": True})
        first = auto.board_status()
        assert "first.md" in first["start_error"] and any(flow.AUTO in s for s in shows)  # 确实读了配置
        count = len(shows)
        for _ in range(5):
            assert auto.board_status() == first
        assert len(shows) == count
        write(project, "other.txt", "x")
        auto.board_status()
        assert len(shows) > count and all(s.startswith(head(project)) for s in shows[count:])
        count = len(shows)
        auto.board_status()
        assert len(shows) == count
    finally:
        auto.close()


def test_failures_are_not_cached_and_cache_is_bounded(repo, monkeypatch, shows):
    g, commit, real = Git(repo), head(repo), Git._run
    monkeypatch.setattr(Git, "_run", lambda self, *a: (_ for _ in ()).throw(NexusError("坏了")))
    with pytest.raises(NexusError):
        flow.show(g, commit, "app.py")
    monkeypatch.setattr(Git, "_run", real)
    assert b"hello" in flow.show(g, commit, "app.py") and flow.show(g, commit, "none.txt") is None
    monkeypatch.setattr(flow, "CACHE_MAX", 3)
    for i in range(10):
        assert flow.show(g, commit, f"none{i}.txt") is None
    assert len(flow._cache) <= 3


# ---------- 目标分支的提交；启用任务目录后规则从那里读（T-107）；工作目录里的 git 按主目录读规则 ----------


def test_enabled_reads_rules_from_target_commit(project, dbp, nexus_data):  # noqa: F811
    git(project, "branch", "-M", "release")
    write(project, flow.FLOW, '[flow]\nworktree = true\ntarget = "release"\n')
    r = flow.rules(Git(project))
    assert r.flow == flow.Flow(worktree=True, target="release") and r.commit == git(project, "rev-parse", "refs/heads/release").strip()
    auto = Auto(project, dbp, nexus_data, interval=None)
    try:
        assert auto.enable(True)["rules"] == {"commit": r.commit, "notes": []}
        auto.enable(False)
        for move, where in ((("checkout", "-q", "-b", "other"), "在分支 other 上，不在目标分支 release 上"),
                            (("checkout", "-q", "--detach"), "没有检出任何分支，不在目标分支 release 上")):
            git(project, *move)
            with pytest.raises(NexusError, match=where):
                auto.enable(True)
            assert not auto.enabled
        git(project, "checkout", "-q", "release")
        assert auto.enable(True)["enabled"]
    finally:
        auto.close()


def test_enabled_never_mixes_two_commits(project, monkeypatch):  # noqa: F811
    """读完 HEAD 之后目标分支又有新提交：flow.toml 和其他规则都从新的提交重读。"""
    git(project, "branch", "-M", "main")
    write(project, flow.FLOW, "[flow]\nworktree = true\n")
    old, real, moved = head(project), flow.target_commit, []

    def racing(main, target):
        if not moved:
            moved.append(1)
            write(project, flow.FLOW, '[flow]\nworktree = true\nremote = "new"\n')
        return real(main, target)

    monkeypatch.setattr(flow, "target_commit", racing)
    r = flow.rules(Git(project))
    assert r.commit == head(project) != old and r.flow.remote == "new"


def test_current_reads_head_without_git(repo, monkeypatch):
    """看板刷新用的读法：分支、打包过的引用、游离的 HEAD 都从 .git 的文件里认出提交号，和 git 的结果一致；没提交的改动不采用。"""
    git(repo, "branch", "-M", "功能/甲")
    write(repo, flow.FLOW, '[flow]\ntarget = "one"\n')
    write(repo, flow.FLOW, '[flow]\ntarget = "two"\n', commit=False)
    g, asked, real = Git(repo), [], Git.head
    monkeypatch.setattr(Git, "head", lambda self: asked.append(1) or real(self))
    assert flow.current(g).target == "one"
    git(repo, "pack-refs", "--all")
    assert not (repo / ".git" / "refs" / "heads" / "功能" / "甲").exists() and flow.current(g).target == "one"
    commit_all(repo, "two")
    assert flow.current(g).target == "two"
    git(repo, "checkout", "-q", "--detach", "HEAD~1")
    assert flow.current(g).target == "one" and asked == []


def test_current_asks_git_when_files_do_not_tell(repo, tmp_path):
    """主目录自己是独立目录（.git 是文件）时问 git；一个提交都没有时报错。"""
    write(repo, flow.FLOW, '[flow]\ntarget = "one"\n')
    git(repo, "worktree", "add", "-q", "--detach", str(tmp_path / "linked"))
    assert flow.current(Git(tmp_path / "linked")).target == "one"
    with pytest.raises(NexusError, match="至少一个 commit"):
        flow.current(Git(empty_repo(tmp_path / "fresh")))


def test_target_commit(repo):
    git(repo, "branch", "-M", "main")
    g, first = Git(repo), head(repo)
    assert flow.target_commit(g, "main") == first
    with pytest.raises(NexusError, match="在分支 main 上，不在目标分支 master 上"):
        flow.target_commit(g, "master")
    git(repo, "tag", "release")  # 同名标签不算分支
    git(repo, "checkout", "-q", "-b", "task/T-001")
    write(repo, "x.txt", "x")
    with pytest.raises(NexusError, match="在分支 task/T-001 上，不在目标分支 main 上"):
        flow.target_commit(g, "main")
    with pytest.raises(NexusError, match="不在目标分支 release 上"):
        flow.target_commit(g, "release")
    git(repo, "checkout", "-q", "main")
    assert flow.target_commit(g, "main") == first
    git(repo, "checkout", "-q", "--detach")  # 提交号相同也不行：没有检出目标分支
    with pytest.raises(NexusError, match="没有检出任何分支"):
        flow.target_commit(g, "main")


def test_target_branch_without_commit(tmp_path):
    fresh = empty_repo(tmp_path / "fresh")
    git(fresh, "symbolic-ref", "HEAD", "refs/heads/main")
    with pytest.raises(NexusError, match="目标分支 main 还没有提交"):
        flow.target_commit(Git(fresh), "main")


def test_rules_come_from_main_checkout_not_task_worktree(project, tmp_path):  # noqa: F811
    """任务分支里改了规则并提交：传入工作目录的 git，读到的仍是主目录的版本。"""
    work = tmp_path / "wt"
    git(project, "worktree", "add", "-q", "-b", "task/T-001", str(work))
    configure(work, max_rounds=9)
    commit_all(work, "agent changes rules")
    r = flow.rules(Git(work, main=project))
    assert r.commit == head(project) != head(work) and load_settings(r).max_rounds == 3


def test_all_rule_files_are_listed_and_protected():
    """FILES 里的每个配置文件都在写死的受保护路径里。"""
    assert len(flow.FILES) == 6
    for rel in flow.FILES:
        assert any(rel == p or p.endswith("/") and rel.startswith(p) for p in scheduler.BASE), rel
    assert json.dumps(flow.FILES)  # 都是普通字符串
