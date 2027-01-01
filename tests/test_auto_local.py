"""T-154：本机的 Claude 设置 .claude/settings.local.json。调起之前就有的不让自动流转停下，自动调起的 Claude 带 --setting-sources user,project
不读它；运行期间它变了照旧整体停下。另有向导第三步用的 security.ready（自动流转现在能不能开工）。

三家 CLI 和测试命令都是假的（沿用 test_auto.py、test_checks.py）。conftest.py 里把 doctor.skips_local 换成了一律支持，
查 claude --help 的过程在这里换回真的来测，只是不启动程序，输出是固定的。
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from nexus import doctor, flow, security, worktree
from nexus.auto import checks, scheduler, starter
from nexus.auto.scheduler import Auto, load_settings
from nexus.chat import agents
from nexus.gitops import Git
from nexus.tools import attach

from .conftest import commit_all, git, init_repo
from .test_auto import FIXED, app_client, calls, draft_command, fake_clis, make, project, review_args, status, to_review  # noqa: F401
from .test_auto_start import first_md, new  # noqa: F401
from .test_checks import enable_tests, paused, real_test_process, result, use  # noqa: F401
from .test_prepare import ON, put_flow

LOCAL = scheduler.LOCAL
CONTENT = '{"enabledMcpjsonServers": ["nexus"]}\n'
FIRST, REVIEW, REWORK = "claude first T-001", "codex review T-001", "claude implement T-001"
HELP = "Options:\n  --settings <file>            Path\n  --setting-sources <sources>  Comma-separated list\n"
SKIPS_LOCAL = doctor.skips_local  # 真的那个：conftest.py 的 fixture 每个测试都把它换掉


def local(folder: Path, text: str = CONTENT) -> Path:
    path = folder / LOCAL
    path.parent.mkdir(exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def fresh(tmp_path, dbp, nexus_data, monkeypatch):
    """照向导接入的新项目：接入写的文件都提交了，本机设置文件已经有了（在 Claude Code 里同意启用服务时写的）。"""
    repo = init_repo(tmp_path / "shop")
    attach.attach(repo, 8766)
    commit_all(repo, "接入 Nexus")
    local(repo)
    monkeypatch.setenv("FAKE_AUTO_DB", str(dbp))
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    auto = Auto(repo, dbp, nexus_data, interval=None)
    auto.enable(True)
    yield auto
    auto.close()


# ---------- 新接入的项目：第一个任务跑得起来 ----------


@pytest.mark.parametrize("how", ["ignored", "committed"])
def test_freshly_attached_project_runs_first_task_to_approval(fresh, dbp, tmp_path, how):
    repo = fresh.project
    if how == "committed":
        git(repo, "add", "-f", LOCAL)
        git(repo, "commit", "-q", "--no-verify", "-m", "local", "--", LOCAL)
    assert git(repo, "status", "--porcelain") == ""  # 接入写的 .gitignore 让它不算改动
    assert security.ready(fresh) == []
    new(fresh)
    assert [fresh.tick(), fresh.tick()] == [FIRST, REVIEW]
    assert status(dbp, 1) == "approve" and fresh.enabled and fresh.status()["halt"] == ""
    assert calls(tmp_path)[0]["args"] == [*draft_command("claude", "implement")[1:], *FIXED]
    assert (repo / LOCAL).read_text(encoding="utf-8") == CONTENT


def test_arguments_of_first_rework_and_review(first_md, make, project, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    local(project)
    git(project, "add", "-f", LOCAL)
    git(project, "commit", "-q", "--no-verify", "-m", "local")
    auto = make()
    new(auto)
    assert [auto.tick(), auto.tick(), auto.tick()] == [FIRST, REVIEW, REWORK]
    first, codex, rework = calls(tmp_path)
    assert FIXED[1:] == ["--setting-sources", "user,project"] == list(scheduler.SOURCES)
    assert first["args"] == rework["args"] == [*draft_command("claude", "implement")[1:], *FIXED]
    assert "--setting-sources" not in codex["args"]


def test_arguments_when_claude_reviews(make, project, dbp, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "pass")
    auto = make()
    to_review(dbp, project, "codex")
    assert auto.tick() == "claude review T-001"
    assert calls(tmp_path)[0]["args"] == [*review_args(), *FIXED]


# ---------- 运行期间变了：照旧整体停下 ----------


@pytest.mark.parametrize("existed,mode,how", [
    (False, f"write:{LOCAL}+submit", "新建"), (True, f"write:{LOCAL}+submit", "修改"), (True, f"drop:{LOCAL}+submit", "删除")])
def test_change_during_a_call_halts(fresh, dbp, monkeypatch, existed, mode, how):
    if not existed:
        (fresh.project / LOCAL).unlink()
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", mode)
    new(fresh)
    assert fresh.tick() == FIRST and not fresh.enabled
    halt = fresh.status()["halt"]
    assert halt.startswith(f"检测到受保护路径相对 HEAD 有改动：{LOCAL}（运行期间被{how}）。")
    assert f"{LOCAL} 是 Claude Code 在这台电脑上的设置，不用提交，可以删；看过内容没有问题，也可以留着。" in halt
    assert halt.endswith("处理完以后，点页面顶部的「自动流转」开关重新打开。")
    assert fresh.tick() is None and security.ready(fresh) == [halt]
    fresh.enable(True)  # 看过以后重新打开：现在的内容就算调起之前已经有的
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    assert fresh.tick() == REVIEW and status(dbp, 1) == "approve" and fresh.enabled


def test_change_during_a_call_halts_in_task_dir(fresh, dbp, monkeypatch):
    """启用任务目录后查的是任务目录里的那一份；主目录里的本机设置不影响它。"""
    git(fresh.project, "branch", "-M", "main")
    put_flow(fresh.project, ON)
    monkeypatch.setenv("NEXUS_PROJECT", str(fresh.project))
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", f"write:{LOCAL}+submit")
    fresh.enable(True)
    new(fresh)
    assert security.ready(fresh) == [] and fresh.tick() == FIRST
    folder = Path(worktree.record(dbp, 1)["worktree"])
    halt = fresh.status()["halt"]
    assert not fresh.enabled and str(folder) in halt and f"{LOCAL}（运行期间被新建）" in halt and "可以删" in halt
    fresh.enable(True)
    assert fresh.tick() == REVIEW and fresh.enabled


@pytest.mark.parametrize("existed", [False, True])
def test_change_during_project_tests_voids_the_result(make, project, dbp, existed):  # noqa: F811
    enable_tests(project, "pass")
    with open(project / ".git" / "info" / "exclude", "a", encoding="utf-8") as f:
        f.write(LOCAL + "\n")
    if existed:
        local(project)
    auto = make()
    to_review(dbp, project)
    use(project, f"write {LOCAL}", "pass")
    assert [auto.tick(), auto.tick()] == [REVIEW, "nexus test T-001"]
    assert paused(auto).startswith(checks.VOID) and f"{LOCAL}（运行期间被{'修改' if existed else '新建'}）" in paused(auto)


def test_existing_file_does_not_void_project_tests(make, project, dbp):  # noqa: F811
    enable_tests(project, "pass")
    with open(project / ".git" / "info" / "exclude", "a", encoding="utf-8") as f:
        f.write(LOCAL + "\n")
    local(project)
    auto = make()
    to_review(dbp, project)
    assert [auto.tick(), auto.tick()] == [REVIEW, "nexus test T-001"] and result(auto)["state"] == "pass"


# ---------- 只放过这一个完整路径上的普通文件 ----------


@pytest.mark.parametrize("path", [".claude/settings.local.json.bak", ".claude/x/settings.local.json", ".claude/settings.mine.json", "CLAUDE.local.md"])
def test_other_files_still_halt(fresh, path):
    target = fresh.project / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("{}\n", encoding="utf-8")
    assert fresh._guard(load_settings(fresh.project)) is None
    halt = fresh.status()["halt"]
    assert target.name in halt and f"：{LOCAL}。" not in halt and "还没提交过；不需要就可以删，要留下就提交" in halt


@pytest.mark.parametrize("flag", ["assume-unchanged", "skip-worktree"])
def test_index_flags_on_it_still_halt(fresh, flag):
    git(fresh.project, "add", "-f", LOCAL)
    git(fresh.project, "commit", "-q", "--no-verify", "-m", "local")
    assert fresh._guard(load_settings(fresh.project))
    git(fresh.project, "update-index", f"--{flag}", LOCAL)
    assert fresh._guard(load_settings(fresh.project)) is None and f"{LOCAL}（索引标记" in fresh.status()["halt"]


def test_directory_or_link_at_the_same_path_still_halts(fresh, tmp_path):
    path = fresh.project / LOCAL
    path.unlink()
    path.mkdir()
    (path / "x.json").write_text("{}", encoding="utf-8")
    assert fresh._guard(load_settings(fresh.project)) is None
    (path / "x.json").unlink()
    path.rmdir()
    (tmp_path / "real.json").write_text("{}", encoding="utf-8")
    try:
        os.symlink(tmp_path / "real.json", path)
    except OSError:
        return  # 这台电脑不允许建链接，只测上面的目录
    assert fresh._guard(load_settings(fresh.project)) is None


# ---------- 本机版本支不支持 ----------


@pytest.fixture
def probe(monkeypatch):
    """换回真的 skips_local；claude --help 由 doctor.run 启动，这里换成固定的输出，记下启动了几次。"""
    seen = SimpleNamespace(runs=[], code=0, text=HELP, error=None)

    def run(argv, *args, **kw):
        seen.runs.append(argv)
        if seen.error:
            raise seen.error
        return seen.code, seen.text

    monkeypatch.setattr(doctor, "skips_local", SKIPS_LOCAL)
    monkeypatch.setattr(doctor, "SKIPS", set())
    monkeypatch.setattr(doctor, "run", run)
    return seen


def test_supported_version_is_asked_once(probe, tmp_path):
    assert [doctor.skips_local(tmp_path) for _ in range(3)] == [True] * 3
    assert probe.runs == [["claude", "--help"]]


@pytest.mark.parametrize("change", [
    {"text": "Options:\n  --settings <file>\n"}, {"text": "see --setting-sources\n"}, {"text": "  --setting-sources-old <x>\n"},
    {"code": 1}, {"error": OSError("启动不了")}, {"error": TimeoutError()}])
def test_unsupported_or_failed_is_asked_again(probe, tmp_path, change):
    vars(probe).update(change)
    assert doctor.skips_local(tmp_path) is False
    vars(probe).update(code=0, text=HELP, error=None)  # 升级了，或者刚才只是没查成
    assert doctor.skips_local(tmp_path) is True and len(probe.runs) == 2


def test_missing_or_untrusted_program_is_not_started(probe, tmp_path, monkeypatch):
    for found in ((None, None), ("claude", "位置不可信")):
        monkeypatch.setattr(agents, "locate", lambda name, untrusted=(), found=found: found)
        assert doctor.skips_local(tmp_path) is False
    assert probe.runs == []


def test_unsupported_version_keeps_the_old_rule(probe, fresh, dbp, tmp_path):
    """不支持时照原来的规则：有这个文件就停下，调起时也不带这个参数。"""
    probe.text = "Options:\n"
    new(fresh)
    assert fresh.tick() is None and not fresh.enabled and calls(tmp_path) == []
    halt = fresh.status()["halt"]
    assert f"有改动：{LOCAL}。" in halt and "可以删；想留着，要先把 Claude Code 升级到支持 --setting-sources 的版本" in halt
    assert security.overview(fresh.git, dbp)["local"] is False
    (fresh.project / LOCAL).unlink()
    fresh.enable(True)
    assert fresh.tick() == FIRST and calls(tmp_path)[0]["args"] == [*draft_command("claude", "implement")[1:], FIXED[0]]


# ---------- 停下时写给普通用户看的办法 ----------


def test_halt_says_what_each_file_is_and_what_to_do(fresh):
    (fresh.project / "AGENTS.md").write_text("# 改了\n", encoding="utf-8")
    (fresh.project / ".codex" / "new.toml").write_text("x\n", encoding="utf-8")
    assert fresh._guard(load_settings(fresh.project)) is None
    halt = fresh.status()["halt"]
    assert "AGENTS.md 是写给 AI 的项目规则，提交过，不要删；想留下改动就提交，不想要就还原。" in halt
    assert ".codex/new.toml 是Codex 的项目配置，还没提交过；不需要就可以删，要留下就提交。" in halt
    assert LOCAL not in halt and halt.endswith("处理完以后，点页面顶部的「自动流转」开关重新打开。")


def test_advice_keeps_brackets_in_file_names(fresh):
    """文件名里有中文括号时，仍按完整的路径查提交过没有：提交过的不能说成可以删。"""
    rel = ".claude/规则（旧）.json"
    path = fresh.project / rel
    path.write_text("{}\n", encoding="utf-8")
    assert f"{rel} 是Claude Code 的项目配置，还没提交过；不需要就可以删" in attach.advice(fresh.git, [rel])
    git(fresh.project, "add", rel)
    git(fresh.project, "commit", "-q", "--no-verify", "-m", "rules")
    path.write_text("[]\n", encoding="utf-8")
    assert fresh._guard(load_settings(fresh.project)) is None
    assert f"{rel} 是Claude Code 的项目配置，提交过，不要删；" in fresh.status()["halt"]
    for mark in ("（已提交）", "（索引标记 S）"):
        assert f"{rel} 是Claude Code 的项目配置，提交过，不要删；" in attach.advice(fresh.git, [rel + mark])
    assert attach.advice(fresh.git, ["（git 检查失败：第一行\n第二行（x））"]) == ""
    assert attach.advice(fresh.git, ["HEAD（运行期间从 a 变成了 b；agent 不能提交）"]).startswith("运行期间有新的提交")


# ---------- 向导第三步：能不能开工 ----------


def test_ready_reasons(fresh, dbp, nexus_data):
    repo = fresh.project
    assert security.ready(fresh) == []
    (repo / "app.py").write_text("改到一半\n", encoding="utf-8")
    assert security.ready(fresh) == ["项目里有还没提交的改动，新任务不会开始。请先提交或还原。"]
    git(repo, "checkout", "--", "app.py")
    (repo / ".claude" / "x.json").write_text("{}", encoding="utf-8")
    [why] = security.ready(fresh)
    assert why.startswith("有受保护的文件改了还没处理：.claude/x.json。") and "还没提交过；不需要就可以删" in why
    assert fresh.enabled and fresh.status()["halt"] == ""  # 只读：不关开关
    (repo / ".claude" / "x.json").unlink()
    fresh.enable(False)
    assert security.ready(fresh) == ["自动流转的开关关着。"]
    fresh.stop()
    assert security.ready(fresh) == [fresh.halt] and "已立即停止" in fresh.halt
    fresh.enable(True)
    other = Auto(repo, dbp, nexus_data, interval=None)  # 同一个项目开了第二个看板
    try:
        assert security.ready(other)[0] == other.halt and scheduler.OTHER in other.halt
    finally:
        other.close()
    git(repo, "rm", "-q", ".nexus/auto/first.md")
    git(repo, "commit", "-q", "--no-verify", "-m", "no first")
    assert security.ready(fresh) == [starter.NO_TEMPLATE]
    git(repo, "rm", "-q", flow.AUTO)
    git(repo, "commit", "-q", "--no-verify", "-m", "no auto.toml")
    assert len(security.ready(fresh)) == 1 and ".nexus/auto.toml" in security.ready(fresh)[0]


def test_ready_endpoint(app_client):  # noqa: F811
    app, c = app_client
    assert c.get("/api/auto/ready").json() == {"problems": [starter.NO_TEMPLATE], "enabled": False}


def test_attached_settings_do_not_ask_for_the_server(fresh):
    """新建和接入走的是同一份计划：信任目录以后不再问要不要启用 nexus，也就不会写本机设置文件。"""
    assert json.loads((fresh.project / ".claude/settings.json").read_text(encoding="utf-8"))["enabledMcpjsonServers"] == ["nexus"]
    planned = attach.plan(fresh.project, 8766)
    assert {c.status for c in planned.changes} == {"跳过"}
    assert Git(fresh.project).dirty() is False
