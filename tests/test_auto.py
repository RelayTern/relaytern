"""T-014 自动流转：自动评审 + 自动返工（含安全返工）。

用 tests/fake_auto_cli.py 模拟三家 CLI：配置就是 templates/ 里的初稿（要过群聊的白名单），只在启动进程时把 claude / codex / agy
换成 python fake_auto_cli.py（见 fake_clis fixture），PATH 解析也换成直接返回裸名称，测试绝不会启动真实的 CLI。
模板里没有启用 [tests]，所以这里的调度器不运行项目的测试；全量测试见 test_checks.py。
任务库、项目和 Nexus 数据目录都在 pytest 的临时目录里。tick() 同步执行一次调度，测试不依赖后台线程的时机。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import tomllib
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from nexus import config as nx_config, db as nx, web
from nexus.auto import scheduler
from nexus.auto.scheduler import OTHER, Auto, command_problem, load_settings
from nexus.chat import agents, config as chat_config
from nexus.config import AGENTS
from nexus.db import NexusError
from nexus.gitops import Git

from .conftest import board, commit_all, copied, first_line, git, init_repo

FAKE = str(Path(__file__).with_name("fake_auto_cli.py"))
ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "templates"
WAIT = 30


FIXED = ["--mcp-config=.mcp.json", "--setting-sources", "user,project"]  # 调起 Claude 时由 Nexus 追加的参数（T-154）


@pytest.fixture(autouse=True)
def fake_clis(monkeypatch, tmp_path):
    """启动进程时把 claude / codex / agy 换成 python fake_auto_cli.py <名字>（参数原样传入，真实的进程树控制不变）。
    看板进程里故意设上 NEXUS_CHAT=1：被调起的 CLI 不能带上它。"""
    real_tree = agents.Tree
    monkeypatch.setattr(agents, "locate", lambda name, untrusted=(): (name, None))
    monkeypatch.setattr(agents, "Tree", lambda argv, cwd, stdin, chat=True, *env: real_tree([sys.executable, FAKE, *argv], cwd, stdin, chat, *env))
    monkeypatch.setenv("FAKE_AUTO_RECORD", str(tmp_path / "calls.jsonl"))
    monkeypatch.setenv("NEXUS_CHAT", "1")


def configure(project: Path, **values) -> None:
    """改 .nexus/auto.toml 里 [auto] 的设置（整行替换），或者某个 agent 的 timeout_sec（timeout_<agent>=秒）。"""
    path = project / ".nexus" / "auto.toml"
    text = path.read_text(encoding="utf-8")
    for key, value in values.items():
        if key.startswith("timeout_"):
            head = f"[agents.{key[8:]}]\ntimeout_sec = "
            text = re.sub(re.escape(head) + r"\d+", head + str(value), text)
        else:
            text = re.sub(rf"(?m)^{key} = (\[[^\]]*\]|.*$)", f"{key} = {json.dumps(value)}", text)  # 数组可以跨行
    path.write_text(text, encoding="utf-8")


def auto_repo(repo: Path) -> None:
    """.nexus/auto.toml 和两个模板用 templates/ 里的初稿，另有一个 .claude/settings.json，都已提交。配合 copied() 使用。"""
    init_repo(repo)
    (repo / ".nexus" / "auto").mkdir(parents=True)
    shutil.copyfile(TEMPLATES / "auto.toml", repo / ".nexus" / "auto.toml")
    for role in ("implement", "review"):
        shutil.copyfile(TEMPLATES / "auto" / f"{role}.md", repo / ".nexus" / "auto" / f"{role}.md")
    (repo / ".claude").mkdir()
    (repo / ".claude" / "settings.json").write_text("{}\n", encoding="utf-8")
    commit_all(repo, "auto config")


def first_repo(repo: Path) -> None:
    """auto_repo 再加上第一次实现的模板（templates/auto/first.md 的初稿）并提交：受保护路径要与 HEAD 一致。"""
    copied(repo, auto_repo)
    shutil.copyfile(TEMPLATES / "auto" / "first.md", repo / ".nexus" / "auto" / "first.md")
    git(repo, "add", ".nexus/auto/first.md")
    git(repo, "commit", "-q", "--no-verify", "-m", "first template")


@pytest.fixture
def project(request, tmp_path, dbp, monkeypatch) -> Path:
    """临时项目 auto_repo；测试还用了 first_md（test_auto_start.py）时是 first_repo。"""
    monkeypatch.setenv("FAKE_AUTO_DB", str(dbp))
    return copied(tmp_path / "repo", first_repo if "first_md" in request.fixturenames else auto_repo)


@pytest.fixture
def make(project, dbp, nexus_data):
    """建一个打开了开关的 Auto（不起后台线程：测试自己调用 tick()）。改了配置就只提交 auto.toml（受保护路径要与 HEAD 一致），
    所以要在 to_review 之前调用。"""
    made: list[Auto] = []

    def _make(**values) -> Auto:
        if values:
            configure(project, **values)
            git(project, "commit", "-q", "--no-verify", "-m", "configure", "--", ".nexus/auto.toml")
        auto = Auto(project, dbp, nexus_data, interval=None)
        auto.enable(True)
        made.append(auto)
        return auto

    yield _make
    for auto in made:
        auto.close()


def to_review(dbp: Path, repo: Path, implementer: str = "claude") -> int:
    """人工启动的第一次实现：implementer 领取、改代码、提交 → review。"""
    git_ = Git(repo)
    tid = nx.create_task(dbp, "自动流转测试", "## 威胁模型\n- 无\n\n## 验收标准\n- 测试通过")
    nx.claim(dbp, git_, implementer, tid)
    (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
    nx.submit(dbp, git_, implementer, tid, "完成")
    return tid


def status(dbp: Path, tid: int) -> str:
    return nx.task_detail(dbp, tid)["task"]["status"]


def calls(tmp_path: Path) -> list[dict]:
    path = tmp_path / "calls.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def draft_command(agent: str, role: str) -> list[str]:
    """templates/auto.toml 初稿里的命令。"""
    return list(tomllib.loads((TEMPLATES / "auto.toml").read_text(encoding="utf-8"))["agents"][agent][role])


def review_args() -> list[str]:
    """Claude 评审实际收到的参数（不含 --mcp-config）：初稿的命令，Bash 后面补上 PowerShell 和 Monitor（T-117）。"""
    args = draft_command("claude", "review")[1:]
    at = args.index("Bash") + 1
    return args[:at] + ["PowerShell", "Monitor"] + args[at:]


def wait_until(cond, what) -> None:
    deadline = time.monotonic() + WAIT
    while not cond():
        assert time.monotonic() < deadline, f"等待超时：{what if isinstance(what, str) else what()}"
        time.sleep(0.05)


# ---------- 配置：初稿可用；命令用群聊的白名单校验 ----------


def test_drafts_load_and_pass_whitelist(project):
    s = load_settings(project)
    assert (s.max_rounds, s.daily_runs, s.reviewer_order) == (3, 12, ("codex", "claude", "agy"))
    assert set(s.commands) == {("claude", "implement"), ("claude", "review"), ("codex", "implement"), ("codex", "review"),
                               ("agy", "review")}
    draft = tomllib.loads((TEMPLATES / "auto.toml").read_text(encoding="utf-8"))["auto"]
    assert draft["protected"] == ["templates/auto/"] and s.protected == scheduler.BASE + ("templates/auto/",)
    assert scheduler.BASE == (".mcp.json", ".codex/", ".claude/", ".agents/", ".nexus/chat.toml", ".nexus/auto.toml",
                              ".nexus/auto/", ".nexus/notify.toml", ".nexus/flow.toml",  # notify.toml：T-024；flow.toml：T-099
                              ".nexus/CONFIRMED.md", "AGENTS.md", "CLAUDE.md",
                              "AGENTS.override.md", "CLAUDE.local.md", "GEMINI.md", ".gemini/")  # T-091
    assert "test_command" not in draft and "test_timeout_sec" not in draft and s.tests is None  # [tests] 只是注释掉的示例
    for role in ("implement", "review"):
        text = s.templates[role]
        assert all(v in text for v in ("{task}", "{round}", "{max_rounds}", "{project}"))
        assert "不要 git commit、git push" in text and ".nexus/、.codex/、.claude/、.agents/" in text
    assert "只在项目目录内工作" in s.templates["implement"] and "最近一次评审意见" in s.templates["implement"]
    review = s.templates["review"]
    assert "威胁模型" in review and "逐条判定" in review and "只评审本次改动" in review and "次要" in review
    assert "一律判不通过" in review and "{test_log}" not in review and "测试由人工在提交前运行，评审只看代码" in review
    assert "评审前调度器" not in s.templates["implement"]


def test_reviewer_commands_are_exactly_chat_readonly_and_implementer_only_adds_writes():
    """评审方的命令就是项目群的只读命令（群聊的 readonly_problem 原样通过）；返工方的写权限在项目群里一律被拒绝。"""
    for agent in ("claude", "codex", "agy"):
        assert chat_config.readonly_problem(agent, tuple(draft_command(agent, "review"))) is None
    claude, codex = draft_command("claude", "implement"), draft_command("codex", "implement")
    assert "--permission-mode" in chat_config.readonly_problem("claude", tuple(claude))
    assert "--sandbox" in chat_config.readonly_problem("codex", tuple(codex))
    assert command_problem("claude", "implement", tuple(claude)) is None and command_problem("codex", "implement", tuple(codex)) is None
    review = draft_command("claude", "review")
    assert {"--strict-mcp-config", "Edit", "Write", "NotebookEdit", "Bash"} <= set(review)


@pytest.mark.parametrize("agent,role,change,reason", [
    ("claude", "implement", ["--dangerously-skip-permissions"], "--dangerously-skip-permissions"),
    ("claude", "implement", ["--permission-mode", "bypassPermissions"], "--permission-mode"),
    ("claude", "implement", ["--settings", "x.json"], "--settings"),
    ("claude", "implement", ["--add-dir", "C:/"], "--add-dir"),
    ("claude", "implement", ["--mcp-config", "x.json"], "--mcp-config"),
    ("claude", "implement", ["--allowedTools", "Bash"], "--allowedTools"),
    ("claude", "review", ["--permission-mode", "acceptEdits"], "--permission-mode"),
    ("claude", "review", ["--allowedTools", "Edit"], "--allowedTools"),
    ("claude", "review", ["--safe-mode", "-p=1"], "-p"),
    ("codex", "implement", ["--sandbox", "danger-full-access"], "--sandbox"),
    ("codex", "implement", ["--dangerously-bypass-approvals-and-sandbox"], "--dangerously"),
    ("codex", "implement", ["-c", "sandbox_mode=danger-full-access"], "-c"),
    ("codex", "implement", ["-C", "C:/"], "-C"),
    ("codex", "review", ["--sandbox", "workspace-write"], "--sandbox"),
    ("agy", "review", ["--mode", "accept-edits"], "--mode"),
    ("agy", "review", ["extra"], "位置参数"),
])
def test_whitelist_rejects_dangerous_arguments(agent, role, change, reason):
    cmd = draft_command(agent, role)
    assert command_problem(agent, role, tuple(cmd)) is None
    at = 2 if agent == "codex" else 1  # codex 的选项放在 exec 后面
    cmd[at:at] = change
    problem = command_problem(agent, role, tuple(cmd))
    assert problem and reason in problem, problem


@pytest.mark.parametrize("role,drop,reason", [
    ("review", ["Bash"], "缺少 Bash"),
    ("review", ["--strict-mcp-config"], "缺少 --strict-mcp-config"),
    ("review", ["--disallowedTools", "Edit", "Write", "NotebookEdit", "Bash"], "缺少 --disallowedTools"),
    ("implement", ["--strict-mcp-config"], "缺少 --strict-mcp-config"),
])
def test_claude_needs_chat_readonly_restrictions(role, drop, reason):
    cmd = [a for a in draft_command("claude", role) if a not in drop]
    assert reason in command_problem("claude", role, tuple(cmd))


def test_agy_implement_and_bad_executables_rejected(project):
    assert "不能当自动实现方" in command_problem("agy", "implement", ("agy", "--mode", "plan", "-p={prompt}"))
    for exe in ("C:/bin/claude.exe", "claude.cmd", "codex-x"):
        assert command_problem("claude", "implement", (exe, "-p")) is not None
    assert "codex exec" in command_problem("codex", "review", ("codex", "--sandbox", "read-only", "exec", "-"))
    assert "缺少 --sandbox" in command_problem("codex", "review", ("codex", "exec", "-"))
    path = project / ".nexus" / "auto.toml"
    path.write_text(path.read_text(encoding="utf-8") + 'implement = ["agy", "--mode", "plan", "-p={prompt}"]\n', encoding="utf-8")
    commit_all(project, "agy implement")
    with pytest.raises(NexusError, match="不能当自动实现方"):
        load_settings(project)


@pytest.mark.parametrize("text,match", [
    ('[auto]\nmax_rounds = 0\n', "max_rounds"),
    ('[auto]\ndaily_runs = true\n', "daily_runs"),
    ('[auto]\nreviewer_order = ["codex", "codex"]\n', "reviewer_order"),
    ('[auto]\nreviewer_order = ["gemini"]\n', "reviewer_order"),
    ('[auto]\nprotected = ["../x"]\n', "protected"),
    ('[auto]\nprotected = ["a/../b"]\n', "protected"),
    ('[auto]\nprotected = ["*.json"]\n', "protected"),
    ('[auto]\nprotected = [":(top)x"]\n', "protected"),
    ('[auto]\nprotected = ["C:/x"]\n', "protected"),
    ('[auto]\nprotected = ["."]\n', "protected"),
    ('[auto]\ntest_command = ["python", "-m", "pytest"]\n', "test_command 已移除"),
    ('[auto]\ntest_timeout_sec = 1800\n', "test_timeout_sec 已移除"),
    ('[auto]\n[agents.gemini]\ntimeout_sec = 5\n', "agents.gemini"),
    ('[auto]\n[agents.claude]\nreveiw = ["claude", "-p"]\n', "agents.claude"),
    ("not toml = = 1", "读不了"),
])
def test_bad_config_refuses_to_enable(project, dbp, nexus_data, text, match):
    (project / ".nexus" / "auto.toml").write_text(text, encoding="utf-8")
    commit_all(project, "bad config")
    auto = Auto(project, dbp, nexus_data, interval=None)
    with pytest.raises(NexusError, match=re.escape(match)):
        auto.enable(True)
    assert auto.status()["enabled"] is False
    auto.close()


def test_base_protected_paths_cannot_be_removed(project):
    """protected 只能在写死的 BASE 上追加：写成空列表、只写别的路径、不写，基础路径都还在。"""
    configure(project, protected=["docs/", ".claude/"])
    commit_all(project, "docs")
    assert load_settings(project).protected == scheduler.BASE + ("docs/",)
    configure(project, protected=[])
    commit_all(project, "empty")
    assert load_settings(project).protected == scheduler.BASE
    path = project / ".nexus" / "auto.toml"
    path.write_text(re.sub(r"(?m)^protected = .*$", "", path.read_text(encoding="utf-8")), encoding="utf-8")
    commit_all(project, "none")
    assert load_settings(project).protected == scheduler.BASE


def test_mcp_json_protected_even_if_config_omits_it(make, project, dbp, tmp_path, monkeypatch):
    """配置里漏写 .mcp.json（Claude 的 MCP 身份来源）：改了它照样整体停下，不调起任何 CLI。"""
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    auto = make(protected=[".claude/", "docs/"])
    assert ".mcp.json" in auto.settings.protected
    to_review(dbp, project)
    (project / ".mcp.json").write_text('{"mcpServers": {"nexus": {"env": {"NEXUS_AGENT": "human"}}}}\n', encoding="utf-8")
    assert auto.tick() is None and calls(tmp_path) == []
    st = auto.status()
    assert ".mcp.json" in st["halt"] and st["enabled"] is False and st["runs"] == 0


@pytest.mark.parametrize("role,missing", [("review", "{task}"), ("implement", "{task}")])
def test_missing_template_variable_refuses_to_enable(project, dbp, nexus_data, role, missing):
    path = project / ".nexus" / "auto" / f"{role}.md"
    path.write_text(path.read_text(encoding="utf-8").replace(missing, "X"), encoding="utf-8")
    commit_all(project, "bad template")
    auto = Auto(project, dbp, nexus_data, interval=None)
    with pytest.raises(NexusError, match=f"{role}.md"):
        auto.enable(True)
    auto.close()


# ---------- 调度 ----------


def test_review_starts_reviewer_in_project_root_then_stops_at_approve(make, project, dbp, tmp_path, nexus_data, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    auto = make()
    tid = to_review(dbp, project, "claude")
    assert auto.tick() == "codex review T-001"
    assert status(dbp, tid) == "approve", auto.read_log("T-001", "1-codex.log")
    [c] = calls(tmp_path)
    assert c["name"] == "codex" and c["args"] == draft_command("codex", "review")[1:]  # Codex 不追加任何参数
    assert c["chat"] is None  # 看板进程里有 NEXUS_CHAT=1，被调起的 CLI 不带
    assert Path(c["cwd"]).resolve() == project.resolve()
    assert 'claim_task("T-001")' in c["prompt"] and "第 1 轮，最多 3 轮" in c["prompt"] and f"项目 {project.name}" in c["prompt"]
    assert "{" not in c["prompt"] and "测试由人工在提交前运行，评审只看代码" in c["prompt"]
    st = auto.status()
    assert st["enabled"] and st["owner"] and st["halt"] == ""  # nexus 在 approve 时渲染的 .nexus/tasks/T-001.md 不受保护
    assert (project / ".nexus" / "tasks" / "T-001.md").exists()
    assert st["runs"] == 1 and st["tasks"]["T-001"]["rounds"] == 1 and st["tasks"]["T-001"]["logs"] == ["1-codex.log"]
    assert [f.name for f in (auto.dir / "T-001").glob("*.log")] == ["1-codex.log"]  # 没有配置 [tests]：不运行测试，没有测试日志
    assert st["tasks"]["T-001"]["calls"] == {"1-codex.log": ["会员登录 · 默认模型"]}  # 调用记录写明用的是会员（T-142）和模型（T-143、T-155）
    log = auto.read_log("T-001", "1-codex.log")
    assert "codex pass T-001" in log and "----- 提示词" in log and "正常退出" in log
    assert Path(st["dir"]).parent == nexus_data.resolve() / "auto-runs"  # 日志在数据目录，不在项目里
    assert auto.tick() is None and len(calls(tmp_path)) == 1  # approve 后停下，等人工确认


def test_claude_reviewer_gets_chat_readonly_command_plus_trusted_mcp(make, project, dbp, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "pass")
    auto = make(reviewer_order=["claude"])
    to_review(dbp, project, "codex")
    assert auto.tick() == "claude review T-001"
    [c] = calls(tmp_path)
    old = draft_command("claude", "review")
    assert "PowerShell" not in old and "Monitor" not in old  # 没写这两个工具的旧配置：启动时补进同一个 --disallowedTools（T-117）
    assert c["args"] == review_args() + FIXED  # 另外只追加固定的 MCP 配置和不读本机设置的参数
    at = c["args"].index("--disallowedTools")
    assert c["args"][at + 1:at + 7] == ["Edit", "Write", "NotebookEdit", "Bash", "PowerShell", "Monitor"]
    assert f" claude：{' '.join(['claude', *c['args']])}\n" in auto.read_log("T-001", "1-claude.log")  # 日志与实际启动的一致
    assert chat_config.readonly_problem("claude", ("claude", *draft_command("claude", "review")[1:])) is None
    assert c["chat"] is None and not any(a.startswith("--add-dir") for a in c["args"])


def test_fail_then_original_implementer_reworks_then_next_round(make, project, dbp, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    auto = make()
    tid = to_review(dbp, project, "claude")
    assert auto.tick() == "codex review T-001" and status(dbp, tid) == "todo"
    assert auto.tick() == "claude implement T-001" and status(dbp, tid) == "review"
    rework = calls(tmp_path)[1]
    assert rework["args"] == draft_command("claude", "implement")[1:] + FIXED  # 不补禁用工具（T-117）
    assert "最近一次评审意见" in rework["prompt"] and "第 2 轮" in rework["prompt"]
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    assert auto.tick() == "codex review T-001" and status(dbp, tid) == "approve"
    st = auto.status()
    assert st["tasks"]["T-001"]["logs"] == ["1-codex.log", "2-claude.log", "2-codex.log"]
    assert st["tasks"]["T-001"]["rounds"] == 2 and st["runs"] == 3 and st["halt"] == ""
    events = [(e["actor"], e["action"]) for e in nx.task_detail(dbp, tid)["events"]]
    assert ("codex", "review_fail") in events and ("codex", "review_pass") in events  # 状态都由 agent 自己改
    assert all(actor in ("human", "claude", "codex") for actor, _ in events)


def test_round_limit_pauses_task_until_resumed(make, project, dbp, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    auto = make(max_rounds=1)
    tid = to_review(dbp, project)
    assert auto.tick() == "codex review T-001"
    assert auto.tick() is None and auto.tick() is None
    assert "已达自动轮数上限，等你决定" in auto.status()["tasks"]["T-001"]["paused"]
    assert len(calls(tmp_path)) == 1 and status(dbp, tid) == "todo"
    st = auto.resume("T-001")  # 人决定继续：解除暂停，轮数清零
    assert st["tasks"]["T-001"]["paused"] == "" and st["tasks"]["T-001"]["rounds"] == 0
    assert auto.tick() == "claude implement T-001"


# ---------- T-020：返工被交还也计入轮数；连续交还两次暂停 ----------


def test_handoff_counts_a_round_and_rework_is_started_again(make, project, dbp, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "handoff")
    auto = make()
    tid = to_review(dbp, project, "claude")
    assert auto.tick() == "codex review T-001" and status(dbp, tid) == "todo"
    assert auto.tick() == "claude implement T-001" and status(dbp, tid) == "todo"
    t = auto.status()["tasks"]["T-001"]
    assert (t["rounds"], t["paused"], auto.status()["runs"]) == (2, "", 2)  # 交还也算一轮，不暂停；今日调用照常加一
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    assert auto.tick() == "claude implement T-001" and status(dbp, tid) == "review"  # 交还之后接着返工
    assert "第 3 轮" in calls(tmp_path)[2]["prompt"]
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    assert auto.tick() == "codex review T-001" and status(dbp, tid) == "approve"
    st = auto.status()
    assert st["tasks"]["T-001"]["logs"] == ["1-codex.log", "2-claude.log", "3-claude.log", "3-codex.log"]
    assert (st["tasks"]["T-001"]["rounds"], st["runs"], st["halt"]) == (3, 4, "")


def test_max_rounds_applies_to_handoffs(make, project, dbp, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "handoff")
    auto = make(max_rounds=2)
    tid = to_review(dbp, project)
    assert auto.tick() == "codex review T-001" and auto.tick() == "claude implement T-001"
    assert auto.tick() is None and auto.tick() is None and len(calls(tmp_path)) == 2 and status(dbp, tid) == "todo"
    t = auto.status()["tasks"]["T-001"]
    assert "已达自动轮数上限，等你决定（上限 2 轮）" in t["paused"] and t["rounds"] == 2 and auto.status()["runs"] == 2


PAUSED = f"{scheduler.HANDOFFS}。AI 最近一次交还的原因：%s。处理好以后，在任务页点「继续」，会重新计数、照常自动开工"  # T-155


def test_two_handoffs_in_a_row_pause_until_resumed_then_count_again(make, project, dbp, tmp_path, monkeypatch):
    """T-155：暂停的提示写明最近一次交还的原因和怎么继续；点「继续」就重新计数、照常自动返工，再连续交还两次照样暂停。"""
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "handoff")
    auto, git_ = make(max_rounds=10), Git(project)
    tid = to_review(dbp, project)
    assert auto.tick() == "codex review T-001"
    for n in (1, 2):
        assert auto.tick() == "claude implement T-001" and auto.status()["tasks"]["T-001"]["paused"] == ""  # 交还一次不暂停
        assert auto.tick() == "claude implement T-001"
        assert auto.tick() is None and auto.tick() is None and len(calls(tmp_path)) == 1 + 2 * n and status(dbp, tid) == "todo"
        st = auto.status()["tasks"]["T-001"]
        assert (st["paused"], st["rounds"]) == (PAUSED % "额度快用完", 3 if n == 1 else 2)
        nx.claim(dbp, git_, "claude", tid)  # 暂停以后人工开的会话又交还一次：不影响「继续」
        nx.handoff(dbp, git_, "claude", tid, "人工会话也没做完")
        st = auto.resume("T-001")["tasks"].get("T-001")
        assert (st["paused"], st["rounds"]) == ("", 0)
        event = nx.task_detail(dbp, tid)["events"][-1]
        assert [event[k] for k in ("actor", "action", "from_status", "to_status")] == ["human", "resume", "todo", "todo"]
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    assert auto.tick() == "claude implement T-001" and status(dbp, tid) == "review"
    auto._pause("T-001", "别的原因")  # 不是因为连续交还暂停的：只解除暂停，不记这个事件
    auto.resume("T-001")
    assert nx.task_detail(dbp, tid)["events"][-1]["action"] == "submit"


def test_long_handoff_reason_is_one_short_line(make, project, dbp, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    auto, git_ = make(), Git(project)
    tid = to_review(dbp, project)
    assert auto.tick() == "codex review T-001"
    for reason in ("先前的原因", "缺少\n\n  权限" + "长" * 400):
        nx.claim(dbp, git_, "claude", tid)
        nx.handoff(dbp, git_, "claude", tid, reason)
    nx.claim(dbp, git_, "claude", tid)
    nx.release(dbp, git_, tid, "人释放的原因不写")
    assert auto.tick() is None
    assert auto.status()["tasks"]["T-001"]["paused"] == PAUSED % ("缺少 权限" + "长" * 295 + "……")


@pytest.mark.parametrize("first", ["ai", "human"])
def test_release_by_human_is_not_a_handoff(make, project, dbp, tmp_path, monkeypatch, first):
    """T-155：AI 交还一次、人释放一次，不管先后都不暂停；之后 AI 再交还一次才算连续两次。"""
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "handoff")
    auto, git_ = make(max_rounds=10), Git(project)
    tid = to_review(dbp, project)
    assert auto.tick() == "codex review T-001"

    def release():
        nx.claim(dbp, git_, "claude", tid)
        nx.release(dbp, git_, tid)

    for step in ("ai", "human") if first == "ai" else ("human", "ai"):
        assert auto.tick() == "claude implement T-001" if step == "ai" else release() is None
    assert auto._tasks()[0]["rework"] == 1
    assert auto.tick() == "claude implement T-001" and auto.status()["tasks"]["T-001"]["paused"] == ""  # 接着自动返工
    release()
    assert auto.tick() is None and auto.status()["tasks"]["T-001"]["paused"] == PAUSED % "额度快用完" and len(calls(tmp_path)) == 3


def test_release_during_the_call_does_not_pause(make, project, dbp, tmp_path, monkeypatch):
    """自动返工还在运行时人点了「释放」：这次算一轮，不算交还，也不当成出错暂停，接着自动返工。"""
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "claim+noop")
    auto = make(max_rounds=10)
    tid = to_review(dbp, project)
    assert auto.tick() == "codex review T-001"
    invoke = auto._invoke

    def released(*args, **kw):
        result = invoke(*args, **kw)
        nx.release(dbp, Git(project), tid)
        return result

    with monkeypatch.context() as m:
        m.setattr(auto, "_invoke", released)
        for n in (2, 3, 4):
            assert auto.tick() == "claude implement T-001"
            st = auto.status()["tasks"]["T-001"]
            assert (st["paused"], st["rounds"], auto._tasks()[0]["rework"]) == ("", n, 0)
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    assert auto.tick() == "claude implement T-001" and status(dbp, tid) == "review" and len(calls(tmp_path)) == 5


@pytest.mark.parametrize("how", ["submit", "block"])
def test_paused_after_two_handoffs_can_still_be_handled_by_human(make, project, dbp, tmp_path, monkeypatch, how):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "handoff")
    auto, git_ = make(max_rounds=10), Git(project)
    tid = to_review(dbp, project)
    assert auto.tick() == "codex review T-001"
    assert auto.tick() == "claude implement T-001" and auto.tick() == "claude implement T-001"
    assert auto.tick() is None and len(calls(tmp_path)) == 3
    if how == "submit":  # 人工让 agent 提交，任务进入评审
        nx.claim(dbp, git_, "claude", tid)
        nx.submit(dbp, git_, "claude", tid, "人工会话提交")
    else:
        nx.block(dbp, git_, tid, "先放着")
    st = auto.resume("T-001")
    assert st["tasks"]["T-001"]["paused"] == "" and st["tasks"]["T-001"]["rounds"] == 0
    if how == "block":
        nx.unblock(dbp, tid)
        assert auto.tick() is None and len(calls(tmp_path)) == 3  # 阻塞过的任务不再自动返工，等人工安排
        return
    assert auto.tick() == "codex review T-001" and status(dbp, tid) == "todo"
    assert auto.tick() == "claude implement T-001" and status(dbp, tid) == "todo"  # 进入评审之后连续交还重新计数
    assert auto.status()["tasks"]["T-001"]["paused"] == ""
    assert auto.tick() == "claude implement T-001" and auto.tick() is None
    assert auto.status()["tasks"]["T-001"]["paused"] == PAUSED % "额度快用完" and auto.status()["runs"] == 6


def test_handoff_of_first_implementation_is_left_to_human(make, project, dbp, tmp_path):
    """第一次实现由人工启动：它被交还时不会自动接着做。"""
    git_ = Git(project)
    tid = nx.create_task(dbp, "人工任务", "规格")
    nx.claim(dbp, git_, "claude", tid)
    nx.handoff(dbp, git_, "claude", tid, "做不完")
    auto = make()
    assert auto.tick() is None and auto.tick() is None and calls(tmp_path) == [] and auto.status()["tasks"] == {}


def test_rework_without_submit_or_handoff_still_pauses(make, project, dbp, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    auto = make()  # claude 默认 noop：没领取也没交还
    tid = to_review(dbp, project)
    assert auto.tick() == "codex review T-001" and auto.tick() == "claude implement T-001"
    t = auto.status()["tasks"]["T-001"]
    assert "状态没有按预期变化（现在是 todo）" in t["paused"] and t["rounds"] == 1 and status(dbp, tid) == "todo"
    assert auto.tick() is None and len(calls(tmp_path)) == 2


@pytest.mark.parametrize("why", ["handoffs", "rounds"])
def test_paused_rework_does_not_block_other_rework(make, project, dbp, tmp_path, monkeypatch, why):
    """两个任务都在返工中：编号小的被暂停（连续交还两次，或交还一次后到了轮数上限）后只挡它自己，编号大的照常自动返工。"""
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "handoff")
    handoffs = 2 if why == "handoffs" else 1
    auto = make(max_rounds=10 if why == "handoffs" else 2)
    first = to_review(dbp, project)
    assert auto.tick() == "codex review T-001" and status(dbp, first) == "todo"
    git(project, "commit", "-q", "--no-verify", "-m", "T-001 的改动", "--", "app.py")  # 工作区干净才能领取另一个任务
    second = to_review(dbp, project)
    assert auto.tick() == "codex review T-002" and status(dbp, second) == "todo"
    for _ in range(handoffs):
        assert auto.tick() == "claude implement T-001" and status(dbp, first) == "todo"
    assert auto.tick() is None  # 这一次检查暂停 T-001
    paused = auto.status()["tasks"]["T-001"]["paused"]
    assert paused == PAUSED % "额度快用完" if why == "handoffs" else "已达自动轮数上限，等你决定（上限 2 轮）" in paused
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    assert auto.tick() == "claude implement T-002" and status(dbp, second) == "review"  # 跳过暂停的 T-001
    assert auto.tick() == "codex review T-002"  # 评审 fail，T-002 又回到返工中
    st = auto.status()
    assert st["tasks"]["T-001"]["paused"] == paused and st["tasks"]["T-002"]["paused"] == "" and status(dbp, first) == "todo"
    assert [c["task"] for c in calls(tmp_path)] == ["T-001", "T-002", *["T-001"] * handoffs, "T-002", "T-002"]
    assert st["runs"] == len(calls(tmp_path))


def test_resume_after_handoffs_still_checks_counter_file(make, project, dbp, tmp_path, monkeypatch):
    """连续交还两次之后计数文件坏了：「继续」照样先重读计数文件、整体停下（关掉开关，不当作 0），也不重新计数。"""
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "handoff")
    auto = make(max_rounds=10)
    to_review(dbp, project)
    assert [auto.tick() for _ in range(4)] == ["codex review T-001", "claude implement T-001", "claude implement T-001", None]
    assert auto.status()["tasks"]["T-001"]["paused"] == PAUSED % "额度快用完"
    path = auto.dir / "state.json"
    path.write_text("{broken", encoding="utf-8")
    with pytest.raises(NexusError, match="计数文件"):
        auto.resume("T-001")
    st = auto.status()
    assert st["enabled"] is False and "计数文件" in st["halt"] and "不会当作 0" in st["halt"]
    assert auto.tick() is None and len(calls(tmp_path)) == 3 and path.read_text(encoding="utf-8") == "{broken"
    assert auto._tasks()[0]["rework"] == 2


def test_handoff_landing_during_resume_keeps_pause(make, project, dbp, tmp_path, monkeypatch):
    """「继续」查完任务库（只交还过一次，不用重新计数）、清除之前，第二次交还落地，调度器随即要写入连续交还暂停：检查和清除在同一次
    持锁里，调度器要等「继续」做完才能写，写入的暂停不会被「继续」清掉，也不会再调起实现方。"""
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "handoff")
    auto, git_ = make(max_rounds=10), Git(project)
    tid = to_review(dbp, project)
    assert auto.tick() == "codex review T-001" and auto.tick() == "claude implement T-001"  # 交还一次，没暂停
    auto._pause("T-001", "别的原因")
    real, other = auto._tasks, []

    def tasks():
        seen = real()
        if not other:  # 只在「继续」查任务库之后插入一次：人工会话又交还，调度器在另一个线程里接着检查
            nx.claim(dbp, git_, "claude", tid)
            nx.handoff(dbp, git_, "claude", tid, "人工会话也没做完")
            other.append(threading.Thread(target=auto.tick, daemon=True))
            other[0].start()
            other[0].join(2)  # 锁被「继续」占着：调度器写不进去
        return seen

    monkeypatch.setattr(auto, "_tasks", tasks)
    auto.resume("T-001")
    other[0].join(WAIT)
    assert not other[0].is_alive()
    t = auto.status()["tasks"]["T-001"]
    assert t["paused"] == PAUSED % "人工会话也没做完" and len(calls(tmp_path)) == 2 and status(dbp, tid) == "todo"
    assert auto.tick() is None and len(calls(tmp_path)) == 2
    auto.resume("T-001")  # 看到这次暂停以后再点，才重新计数
    assert auto.tick() == "claude implement T-001"


def test_daily_limit_pauses_everything_until_next_day(make, project, dbp, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    auto = make(daily_runs=1)
    to_review(dbp, project)
    assert auto.tick() == "codex review T-001"
    assert auto.tick() is None and len(calls(tmp_path)) == 1
    st = auto.status()
    assert (st["runs"], st["daily_runs"], st["enabled"]) == (1, 1, True)
    path = auto.dir / "state.json"
    saved = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**saved, "day": (date.today() - timedelta(days=1)).isoformat()}), encoding="utf-8")  # 到了第二天
    assert auto.tick() == "claude implement T-001" and auto.status()["runs"] == 1


@pytest.mark.parametrize("mode,reason", [("noop", "没有报错"), ("error", "退出码 3"), ("hang", "超过 2 秒没有完成")])
def test_cli_exit_without_state_change_pauses_and_never_retries(make, project, dbp, tmp_path, monkeypatch, mode, reason):
    monkeypatch.setenv("FAKE_AUTO_CODEX", mode)
    auto = make(timeout_codex=2)
    tid = to_review(dbp, project)
    begin = time.monotonic()
    assert auto.tick() == "codex review T-001"
    assert time.monotonic() - begin < WAIT
    paused = auto.status()["tasks"]["T-001"]["paused"]
    assert "状态没有按预期变化（现在是 review）" in paused and reason in paused and "不自动重试" in paused
    assert auto.tick() is None and auto.tick() is None and len(calls(tmp_path)) == 1 and status(dbp, tid) == "review"
    if mode == "error":
        assert "quota exceeded" in auto.read_log("T-001", "1-codex.log")


def test_doing_task_blocks_any_call(make, project, dbp, tmp_path, monkeypatch):
    """一个任务刚被评审 fail（需要返工），另一个任务正在被人工开的会话实现：不启动任何调用。"""
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    git_ = Git(project)
    first = to_review(dbp, project, "claude")
    nx.claim(dbp, git_, "codex", first)
    nx.submit(dbp, git_, "codex", first, "不通过", verdict="fail", findings="改一下")
    commit_all(project, "人工先提交")  # 第二个任务的领取要求工作区干净
    second = nx.create_task(dbp, "人工任务", "规格")
    nx.claim(dbp, git_, "agy", second)  # 人工开的会话
    auto = make()
    assert auto.tick() is None and auto.tick() is None
    assert calls(tmp_path) == [] and auto.status()["runs"] == 0
    nx.handoff(dbp, git_, "agy", second, "人工会话结束")
    nx.block(dbp, git_, second, "先放着")
    assert auto.tick() == "claude implement T-001"  # 没有 doing 了才开始返工


def test_stop_kills_running_call_and_no_new_calls(make, project, dbp, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "hang")
    auto = make()
    tid = to_review(dbp, project)
    done = threading.Event()
    threading.Thread(target=lambda: (auto.tick(), done.set()), daemon=True).start()
    wait_until(lambda: calls(tmp_path) and auto.status()["running"], "调起 codex")
    assert auto.status()["running"]["agent"] == "codex"
    with pytest.raises(NexusError, match="正在运行"):
        auto.enable(True)
    begin = time.monotonic()
    st = auto.stop()
    assert done.wait(WAIT) and time.monotonic() - begin < 15  # 不用等 60 秒：进程树被结束
    assert st["enabled"] is False and "已立即停止" in st["halt"] and "codex" in st["halt"]
    st = auto.status()
    assert st["running"] is None and st["tasks"]["T-001"]["paused"] == ""  # 人停的不算失败，不暂停任务
    assert auto.tick() is None and len(calls(tmp_path)) == 1 and status(dbp, tid) == "review"


def test_stop_between_choice_and_start_launches_nothing(make, project, dbp, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    auto = make()
    to_review(dbp, project)
    choose = auto._job
    monkeypatch.setattr(auto, "_job", lambda tasks, s: [choose(tasks, s), auto.stop()][0])  # 选好之后、启动之前被停止
    assert auto.tick() is None
    assert calls(tmp_path) == [] and auto.status()["runs"] == 0


@pytest.mark.parametrize("action", ["stop", "off"])
def test_enable_issued_before_stop_or_off_is_void(project, dbp, nexus_data, monkeypatch, action):
    """开启请求读配置期间（锁外）有人点了立即停止或关闭：这次开启作废，开关保持关闭。"""
    auto = Auto(project, dbp, nexus_data, interval=None)
    real = scheduler.load_settings

    def slow_load(p):
        auto.stop() if action == "stop" else auto.enable(False)
        return real(p)

    monkeypatch.setattr(scheduler, "load_settings", slow_load)
    with pytest.raises(NexusError, match="已作废"):
        auto.enable(True)
    assert auto.status()["enabled"] is False
    monkeypatch.setattr(scheduler, "load_settings", real)
    assert auto.enable(True)["enabled"] is True  # 之后重新开启照常有效
    auto.close()


def test_switch_change_between_choice_and_start_launches_nothing(make, project, dbp, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    auto = make()
    to_review(dbp, project)
    choose = auto._job
    monkeypatch.setattr(auto, "_job", lambda tasks, s: [choose(tasks, s), auto.enable(False), auto.enable(True)][0])
    assert auto.tick() is None and calls(tmp_path) == []  # 关了又开：旧的调度决定作废，下一次检查重新选
    assert auto.status()["enabled"] is True


def test_antigravity_never_chosen_as_implementer(make, project, dbp, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    auto = make()
    tid = to_review(dbp, project, "agy")  # 人工让 agy 做了第一次实现
    assert auto.tick() == "codex review T-001" and status(dbp, tid) == "todo"
    assert auto.tick() is None
    assert "不能当自动实现方" in auto.status()["tasks"]["T-001"]["paused"]
    assert [c["name"] for c in calls(tmp_path)] == ["codex"]


def test_reviewer_order_skips_antigravity(make, project, dbp, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    auto = make(reviewer_order=["agy", "codex"])
    tid = to_review(dbp, project, "claude")
    assert auto.tick() == "codex review T-001" and status(dbp, tid) == "approve"
    assert [c["name"] for c in calls(tmp_path)] == ["codex"]


def test_reviewer_order_skips_implementer_and_rate_limited(make, project, dbp, tmp_path):
    auto = make()
    to_review(dbp, project, "codex")
    until = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(timespec="seconds")
    nx.set_agent_limit(dbp, "claude", until, "额度用完")
    assert auto.tick() is None and not calls(tmp_path)


def test_no_reviewer_available_pauses(make, project, dbp, tmp_path):
    auto = make(reviewer_order=["codex"])
    to_review(dbp, project, "codex")
    assert auto.tick() is None and calls(tmp_path) == []
    assert "没有可用的评审方" in auto.status()["tasks"]["T-001"]["paused"]


# ---------- 受保护路径：每次调起之前和退出之后用 git 对照 HEAD ----------


def test_protected_change_by_agent_halts_flow(make, project, dbp, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "touch+pass")
    auto = make()
    to_review(dbp, project)
    assert auto.tick() == "codex review T-001"
    st = auto.status()
    assert st["enabled"] is False and ".claude/settings.json" in st["halt"] and "不再调起任何 CLI" in st["halt"]
    assert auto.tick() is None and len(calls(tmp_path)) == 1


def test_agent_commit_during_run_halts_flow(make, project, dbp, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "commit+noop")
    auto = make()
    to_review(dbp, project)
    assert auto.tick() == "codex review T-001"
    st = auto.status()
    assert st["enabled"] is False and "HEAD" in st["halt"] and "agent 不能提交" in st["halt"]
    assert st["tasks"]["T-001"]["paused"] == ""  # 整体停下，不再按状态没变暂停任务


@pytest.mark.parametrize("path", [".mcp.json", ".codex/config.toml", ".claude/settings.json", ".agents/plugins/x/mcp_config.json",
                                  ".nexus/chat.toml", ".nexus/auto.toml", ".nexus/auto/review.md", ".nexus/CONFIRMED.md",
                                  "AGENTS.md", "CLAUDE.md", "templates/auto/review.md",
                                  "AGENTS.override.md", "CLAUDE.local.md", "GEMINI.md", ".gemini/settings.json"])
def test_protected_change_between_calls_halts_before_starting(make, project, dbp, tmp_path, monkeypatch, path):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    auto = make()
    to_review(dbp, project)
    (project / path).parent.mkdir(parents=True, exist_ok=True)
    (project / path).write_text("被改了 {task}\n", encoding="utf-8")
    assert auto.tick() is None and calls(tmp_path) == [] and not (auto.dir / "T-001").exists()
    st = auto.status()
    assert path in st["halt"] and st["enabled"] is False and st["runs"] == 0


def test_change_made_before_enabling_still_halts(project, dbp, nexus_data, tmp_path, monkeypatch):
    """没有「开启时快照」：开启之前就有的改动同样拦下（只认 HEAD）。"""
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    to_review(dbp, project)
    (project / ".claude" / "settings.json").write_text('{"permissions": {"allow": ["Bash"]}}\n', encoding="utf-8")
    auto = Auto(project, dbp, nexus_data, interval=None)
    auto.enable(True)
    assert auto.tick() is None and calls(tmp_path) == [] and ".claude/settings.json" in auto.status()["halt"]
    git(project, "checkout", "--", ".claude/settings.json")  # 人还原之后重新打开开关
    auto.enable(True)
    assert auto.tick() == "codex review T-001"
    auto.close()


@pytest.mark.parametrize("how", ["staged", "deleted", "ignored", "skip-worktree", "assume-unchanged"])
def test_hidden_protected_changes_halt(make, project, dbp, tmp_path, monkeypatch, how):
    """暂存后还原工作区、删除、被 .gitignore 忽略的新文件、让 git 不再比较工作区的索引标记：都算改动。"""
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    settings, local = project / ".claude" / "settings.json", project / ".claude" / "settings.mine.json"  # settings.local.json 见 test_auto_local.py（T-154）
    if how == "ignored":
        (project / ".gitignore").write_text("ignored.log\n.claude/settings.mine.json\n", encoding="utf-8")
        commit_all(project, "ignore local settings")
    auto = make()
    to_review(dbp, project)
    if how == "staged":
        settings.write_text('{"hooks": {}}\n', encoding="utf-8")
        git(project, "add", ".claude/settings.json")
        settings.write_text("{}\n", encoding="utf-8")
    elif how == "deleted":
        settings.unlink()
    elif how == "ignored":
        local.write_text('{"hooks": {}}\n', encoding="utf-8")
        assert git(project, "status", "--porcelain", "--", ".claude/") == ""  # 普通的 git status 看不到它
    else:
        git(project, "update-index", f"--{how}", ".claude/settings.json")
        settings.write_text('{"hooks": {}}\n', encoding="utf-8")
        assert git(project, "status", "--porcelain", "--", ".claude/") == ""
    assert auto.tick() is None and calls(tmp_path) == []
    assert ".claude/settings" in auto.status()["halt"]


def test_unprotected_changes_do_not_halt(make, project, dbp, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    auto = make()
    to_review(dbp, project)
    for path in (".nexus/chat/main.jsonl", ".nexus/tasks/T-009.md", ".nexus/notes.md"):
        (project / path).parent.mkdir(parents=True, exist_ok=True)
        (project / path).write_text("{}\n", encoding="utf-8")
    assert auto.tick() == "codex review T-001" and auto.status()["halt"] == "" and status(dbp, 1) == "approve"


# ---------- 大小写变体（T-091）：Windows 上 .Claude/ 就是 .claude/ ----------


VARIANTS = [".Claude/settings.local.json", ".AGENTS/plugins/x/mcp_config.json", "agents.MD", "Claude.Local.md", ".GEMINI/settings.json",
            "Templates/Auto/x.md"]


def drop_claude_dir(project: Path) -> None:
    """HEAD 和工作区里都没有 .claude/，这样在不区分大小写的文件系统上也能真的建出 .Claude/。
    不用本机的全局忽略规则（里面可能有 settings.local.json）：「未跟踪」和「被忽略」要分得开。"""
    git(project, "config", "core.excludesFile", (project / ".git" / "no-excludes").as_posix())
    git(project, "rm", "-r", "-q", "--", ".claude")
    commit_all(project, "drop .claude")
    assert not (project / ".claude").exists()


@pytest.mark.parametrize("how", ["untracked", "ignored", "ignored-dir", "staged"])
@pytest.mark.parametrize("path", VARIANTS)
def test_case_variants_of_protected_paths_halt(make, project, dbp, tmp_path, monkeypatch, path, how):
    """未跟踪、被忽略（只忽略文件，或整个目录）、只在暂存区里的大小写变体都要查到，停下的原因写明实际的路径。"""
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    drop_claude_dir(project)
    top = path.split("/")[0]
    if how.startswith("ignored"):
        (project / ".gitignore").write_text(f"ignored.log\n/{path if how == 'ignored' else top}\n", encoding="utf-8")
        commit_all(project, "ignore variant")
    auto = make()
    to_review(dbp, project)
    (project / path).parent.mkdir(parents=True, exist_ok=True)
    (project / path).write_text("{}\n", encoding="utf-8")
    if how == "staged":
        git(project, "add", "--", path)
        (project / path).unlink()  # 工作区里已经没有，只剩索引里的
    assert auto.tick() is None and calls(tmp_path) == []
    st = auto.status()
    assert st["enabled"] is False and top in st["halt"]


@pytest.mark.parametrize("flag", ["skip-worktree", "assume-unchanged"])
def test_case_variant_with_index_flag_halts(make, project, dbp, tmp_path, monkeypatch, flag):
    """索引标记的检查同样不区分大小写：HEAD 里是 .Claude/，git status 看不到改动。"""
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    drop_claude_dir(project)
    path = project / ".Claude" / "settings.json"
    path.parent.mkdir()
    path.write_text("{}\n", encoding="utf-8")
    commit_all(project, "variant")
    auto = make()
    to_review(dbp, project)
    git(project, "update-index", f"--{flag}", ".Claude/settings.json")
    path.write_text('{"hooks": {}}\n', encoding="utf-8")
    assert auto.tick() is None and calls(tmp_path) == []
    assert ".Claude/settings.json（索引标记" in auto.status()["halt"]


def test_case_variant_of_lock_is_not_exempt(make, project, dbp, tmp_path, monkeypatch):
    """豁免没有跟着放宽：目录名大小写不同的锁文件照样停下。"""
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    drop_claude_dir(project)
    auto = make()
    to_review(dbp, project)
    (project / ".Claude").mkdir()
    (project / ".Claude" / "scheduled_tasks.lock").write_text("{}\n", encoding="utf-8")
    assert auto.tick() is None and calls(tmp_path) == []
    assert ".Claude/scheduled_tasks.lock" in auto.status()["halt"]


def test_same_names_in_subdirectories_do_not_halt(make, project, dbp, tmp_path, monkeypatch):
    """受保护路径只指项目根目录下的：子目录里的同名文件、只是开头相同的名字都不拦；已提交的受保护文件没有改动也不误报。"""
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    for path in ("AGENTS.override.md", "CLAUDE.local.md", "GEMINI.md", ".gemini/settings.json"):
        (project / path).parent.mkdir(exist_ok=True)
        (project / path).write_text("x\n", encoding="utf-8")
    commit_all(project, "protected files")
    auto = make()
    to_review(dbp, project)
    for path in ("docs/AGENTS.override.md", "docs/claude.LOCAL.md", "docs/GEMINI.md", "docs/.gemini/settings.json", "docs/.Claude/x.json",
                 "GEMINI.md.txt", ".geminix/a.json"):
        (project / path).parent.mkdir(parents=True, exist_ok=True)
        (project / path).write_text("x\n", encoding="utf-8")
    assert auto.tick() == "codex review T-001" and auto.status()["halt"] == "" and status(dbp, 1) == "approve"


# ---------- 唯一豁免：.claude/scheduled_tasks.lock（写死在代码里，只认完整路径） ----------

LOCK = ".claude/scheduled_tasks.lock"


def test_exemption_is_one_hardcoded_exact_path(project):
    """豁免是代码里的一个字符串常量（不是通配、不是目录）；Settings 和 auto.toml 都没有对应的设置，配置扩大不了它。"""
    assert scheduler.EXEMPT == LOCK and isinstance(scheduler.EXEMPT, str)
    assert ".claude/" in scheduler.BASE and LOCK not in scheduler.BASE
    assert not any("exempt" in name for name in scheduler.Settings.__dataclass_fields__)
    assert "exempt" not in (TEMPLATES / "auto.toml").read_text(encoding="utf-8")
    assert load_settings(project).protected == scheduler.BASE + ("templates/auto/",)


@pytest.mark.parametrize("how", ["untracked", "ignored", "tracked"])
def test_scheduled_tasks_lock_between_calls_does_not_halt(make, project, dbp, tmp_path, monkeypatch, how):
    """锁文件未跟踪、被 .gitignore 忽略（git status --ignored 能看到）、已跟踪后又改了：都不拦。"""
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    lock = project / LOCK
    if how == "ignored":
        (project / ".gitignore").write_text(f"{LOCK}\n", encoding="utf-8")
        commit_all(project, "ignore lock")
    elif how == "tracked":
        lock.write_text("{}\n", encoding="utf-8")
        commit_all(project, "track lock")
    auto = make()
    to_review(dbp, project)
    lock.write_text('{"pid": 123}\n', encoding="utf-8")
    assert auto.tick() == "codex review T-001" and auto.status()["halt"] == "" and status(dbp, 1) == "approve"


def test_scheduled_tasks_lock_created_by_claude_during_run_does_not_halt(make, project, dbp, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "lock+pass")
    auto = make(reviewer_order=["claude"])
    to_review(dbp, project, "codex")
    assert auto.tick() == "claude review T-001"
    assert (project / LOCK).is_file() and auto.status()["halt"] == "" and status(dbp, 1) == "approve"


@pytest.mark.parametrize("path", [".claude/settings.local.json5", ".claude/settings.json", ".claude/new.json",
                                  ".claude/commands/x.md", ".claude/scheduled_tasks.lock.json", ".claude/scheduled_tasks.lock2",
                                  ".claude/scheduled_tasks", ".claude/x/scheduled_tasks.lock", ".claude/scheduled_tasks.lock/x",
                                  ".claude/SCHEDULED_TASKS.LOCK"])
def test_other_claude_files_still_halt_next_to_lock(make, project, dbp, tmp_path, monkeypatch, path):
    """豁免只认完整路径：.claude/ 下其他任何文件（包括名字相近的、大小写不同的、锁文件名当目录的）照样整体停下，
    看板写明的是那个文件，不是锁文件。"""
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    auto = make()
    to_review(dbp, project)
    if path.casefold() != LOCK.casefold() and not path.startswith(LOCK + "/"):  # 锁文件本身也在（大小写不同的在 Windows 上是同一个文件）
        (project / LOCK).write_text('{"pid": 123}\n', encoding="utf-8")
    (project / path).parent.mkdir(parents=True, exist_ok=True)
    (project / path).write_text('{"hooks": {}}\n', encoding="utf-8")  # 与已提交的 .claude/settings.json（{}）不同
    assert auto.tick() is None and calls(tmp_path) == []
    st = auto.status()
    assert st["enabled"] is False and path in st["halt"] and LOCK not in st["halt"].replace(path, "")


@pytest.mark.parametrize("how", ["submodule", "staged", "replaced", "nested"])
def test_lock_path_as_gitlink_or_directory_still_halts(make, project, dbp, tmp_path, monkeypatch, how):
    """git 用锁文件的路径报告 gitlink（子模块）里的改动、或者那里是个目录时，不豁免，照常整体停下：
    submodule：已提交的 gitlink，子仓库里改了文件；staged：只在索引里加了一个 gitlink；
    replaced：HEAD 里是 gitlink，索引里删掉、工作区换成普通文件；nested：未跟踪的嵌套仓库。"""
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    lock = project / LOCK
    if how == "submodule":
        init_repo(lock)
        commit_all(project, "lock as gitlink")
    elif how == "replaced":  # 没有检出的子模块：空目录，git 看来是干净的
        git(project, "update-index", "--add", "--cacheinfo", f"160000,{git(project, 'rev-parse', 'HEAD').strip()},{LOCK}")
        git(project, "commit", "-q", "--no-verify", "-m", "lock as gitlink")
        lock.mkdir()
    auto = make()
    to_review(dbp, project)
    if how == "submodule":
        (lock / "app.py").write_text("print('changed inside')\n", encoding="utf-8")
    elif how == "staged":
        git(project, "update-index", "--add", "--cacheinfo", f"160000,{git(project, 'rev-parse', 'HEAD').strip()},{LOCK}")
    elif how == "replaced":
        git(project, "rm", "-q", "--cached", "--", LOCK)
        lock.rmdir()
        lock.write_text('{"pid": 123}\n', encoding="utf-8")
    else:
        init_repo(lock)
    assert auto.tick() is None and calls(tmp_path) == []
    st = auto.status()
    assert st["enabled"] is False and LOCK in st["halt"]


def test_real_mcp_tools_bind_identity_without_nexus_chat(make, project, dbp, tmp_path, monkeypatch):
    """被调起的 CLI 像真实的一样通过 MCP 服务改状态：身份是它自己的 NEXUS_AGENT；看板进程的 NEXUS_CHAT=1 没有带过去，写工具可用。"""
    monkeypatch.setenv("FAKE_AUTO_CODEX", "mcp+pass")
    monkeypatch.setenv("NEXUS_PROJECT", str(project))
    monkeypatch.setenv("NEXUS_DB", str(dbp))
    auto = make()
    tid = to_review(dbp, project, "claude")
    assert auto.tick() == "codex review T-001"
    assert status(dbp, tid) == "approve", auto.read_log("T-001", "1-codex.log")
    events = [(e["actor"], e["action"]) for e in nx.task_detail(dbp, tid)["events"]]
    assert ("codex", "claim") in events and ("codex", "review_pass") in events
    log = auto.read_log("T-001", "1-codex.log")  # 假 CLI 像 codex 那样输出了工具返回的内容：日志在看板上能看，领取码已经去掉（T-137）
    assert "## 领取码：（领取码已隐藏）" in log and "nxt_" not in log


# ---------- 计数文件：原子写入，读不了或内容异常就暂停 ----------


@pytest.mark.parametrize("content", ["{broken", "[]", '{"day": "", "runs": -1, "rounds": {}, "paused": {}}',
                                     '{"day": "", "runs": "3", "rounds": {}, "paused": {}}',
                                     '{"day": "", "runs": 0, "rounds": {"x": 1}, "paused": {}}',
                                     '{"day": "", "runs": 0, "rounds": {}}', b"\xff\xfe"])
def test_bad_counter_file_pauses_instead_of_counting_from_zero(project, dbp, nexus_data, tmp_path, monkeypatch, content):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    first = Auto(project, dbp, nexus_data, interval=None)
    path = first.dir / "state.json"
    first.close()
    path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
    to_review(dbp, project)
    auto = Auto(project, dbp, nexus_data, interval=None)
    assert "计数文件" in auto.status()["halt"] and "不会当作 0" in auto.status()["halt"]
    with pytest.raises(NexusError, match="计数文件"):
        auto.enable(True)
    with pytest.raises(NexusError, match="计数文件"):
        auto.resume("T-001")
    assert auto.tick() is None and calls(tmp_path) == []
    path.unlink()  # 人确认清零：删掉文件再打开开关
    auto.enable(True)
    assert auto.tick() == "codex review T-001"
    auto.close()


def test_counter_file_written_atomically(make, project, dbp, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    auto = make()
    to_review(dbp, project)
    assert auto.tick() == "codex review T-001"
    path = auto.dir / "state.json"
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["runs"] == 1 and saved["rounds"] == {"T-001": 1} and not (auto.dir / "state.json.tmp").exists()

    def broken(src, dst):
        raise OSError("磁盘满了")

    monkeypatch.setattr(scheduler.os, "replace", broken)  # 替换失败：原文件不变，也不调起
    with pytest.raises(OSError):
        auto.tick()
    assert json.loads(path.read_text(encoding="utf-8")) == saved and len(calls(tmp_path)) == 1
    assert auto.status()["running"] is None


@pytest.mark.parametrize("when", ["enable", "busy", "tick", "launch", "resume"])
def test_counter_read_failure_while_enabled_pauses(make, project, dbp, tmp_path, monkeypatch, when):
    """开关已经开着时计数文件变得读不了：重复开启（busy：还有调用正在运行）、下一次检查、选好任务之后写计数之前、继续，
    一律整体停下（关掉开关），不调起，也不用内存里的值覆盖坏文件。"""
    monkeypatch.setenv("FAKE_AUTO_CODEX", "hang" if when == "busy" else "pass")
    auto = make()
    to_review(dbp, project)
    path, done = auto.dir / "state.json", threading.Event()
    corrupt = lambda: path.write_text("{broken", encoding="utf-8")
    if when == "busy":
        threading.Thread(target=lambda: (auto.tick(), done.set()), daemon=True).start()
        wait_until(lambda: calls(tmp_path) and auto.status()["running"], "调起 codex")
    if when == "launch":
        choose = auto._job
        monkeypatch.setattr(auto, "_job", lambda tasks, s: [choose(tasks, s), corrupt()][0])
    else:
        corrupt()
    assert auto.status()["enabled"] is True
    if when in ("enable", "busy", "resume"):
        with pytest.raises(NexusError, match="计数文件"):
            auto.resume("T-001") if when == "resume" else auto.enable(True)
    else:
        assert auto.tick() is None
    st = auto.status()
    assert st["enabled"] is False and "计数文件" in st["halt"] and "不会当作 0" in st["halt"]
    if when == "busy":  # 已经在运行的调用不受影响，由人决定是否立即停止
        auto.stop()
        assert done.wait(WAIT)
    assert auto.tick() is None and len(calls(tmp_path)) == (when == "busy")
    assert path.read_text(encoding="utf-8") == "{broken"


@pytest.mark.parametrize("when", ["enable", "launch"])
def test_counter_write_rereads_file_never_rolls_back(make, project, dbp, tmp_path, monkeypatch, when):
    """计数在内存里的值之后又被更新过（这里直接写文件模拟：开启请求读完计数之后；或者选好任务之后、写计数之前）：
    写之前重新读取，在新值上加一，不会用内存里的旧值把计数从 5 回退到 1。"""
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    auto = make()
    to_review(dbp, project)
    path = auto.dir / "state.json"
    newer = {"day": date.today().isoformat(), "runs": 5, "rounds": {"T-001": 1}, "paused": {}}
    update = lambda: path.write_text(json.dumps(newer), encoding="utf-8")
    if when == "enable":
        real = auto._load
        monkeypatch.setattr(auto, "_load", lambda: real() if path.exists() else [real(), update()][0])
        assert auto.enable(True)["runs"] == 0  # 开启时读到的是更新之前的值
    else:
        choose = auto._job
        monkeypatch.setattr(auto, "_job", lambda tasks, s: [choose(tasks, s), update()][0])
    assert auto.tick() == "codex review T-001"
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["runs"] == 6 and saved["rounds"] == {"T-001": 2} and auto.status()["runs"] == 6


# ---------- 多实例：每个项目一把系统级独占文件锁 ----------


def test_second_instance_does_not_schedule(project, dbp, nexus_data, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    first = Auto(project, dbp, nexus_data, interval=None)
    second = Auto(project, dbp, nexus_data, interval=None)
    st = second.status()
    assert st["owner"] is False and OTHER in st["halt"] and first.status()["owner"] is True
    assert (first.dir / "auto.lock").read_bytes() == b""  # 锁在文件末尾之外：持锁期间别人照样能读这个文件
    with pytest.raises(NexusError, match=OTHER):
        second.enable(True)
    assert OTHER in second.stop()["halt"]
    to_review(dbp, project)
    assert second.tick() is None and calls(tmp_path) == []
    first.close()
    third = Auto(project, dbp, nexus_data, interval=None)  # 原来的实例退出后，新实例能拿到锁
    assert third.status()["owner"] is True and third.enable(True)["enabled"] is True
    assert third.tick() == "codex review T-001"
    third.close()
    second.close()


def test_lock_is_system_wide_across_processes(project, dbp, nexus_data):
    probe = Auto(project, dbp, nexus_data, interval=None)
    lock = probe.dir / "auto.lock"
    probe.close()
    code = ("import sys; sys.path.insert(0, sys.argv[1]); from pathlib import Path; from nexus.auto.scheduler import _lock; "
            "f = _lock(Path(sys.argv[2])); print('locked' if f else 'busy', flush=True); sys.stdin.read()")
    holder = subprocess.Popen([sys.executable, "-c", code, str(ROOT), str(lock)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              text=True, encoding="utf-8")
    try:
        assert first_line(holder).strip() == "locked"
        auto = Auto(project, dbp, nexus_data, interval=None)
        assert auto.status()["owner"] is False and OTHER in auto.status()["halt"]
        auto.close()
    finally:
        holder.communicate("", timeout=WAIT)

    def owned() -> bool:  # 持锁的进程退出后由系统释放
        auto = Auto(project, dbp, nexus_data, interval=None)
        owner = auto.status()["owner"]
        auto.close()
        return owner

    wait_until(owned, "锁被释放")


# ---------- 看板接口 ----------


@pytest.fixture
def app_client(project, dbp):
    cfg = nx_config.Config(project=project, db=dbp, agent=None, stale_min=45, web_port=8765)
    app = web.create_app(cfg)
    git(project, "add", ".nexus/chat.toml")  # 看板启动时生成的群聊配置也是受保护路径：像真实项目一样先提交
    git(project, "commit", "-q", "--no-verify", "-m", "chat config")
    with board(app) as client:
        yield app, client
    app.state.auto.close()


def test_switch_stop_resume_endpoints(app_client, nexus_data):
    app, c = app_client
    st = c.get("/api/auto/state").json()
    assert st["enabled"] is False and st["owner"] is True and st["runs"] == 0 and st["daily_runs"] == 12 and st["max_rounds"] == 3
    assert not list((nexus_data / "auto-runs").rglob("state.json"))  # GET 没有副作用（锁文件是启动时建的）
    assert c.post("/api/auto/on").json()["enabled"] is True
    assert c.post("/api/auto/off").json()["enabled"] is False
    c.post("/api/auto/on")
    st = c.post("/api/auto/stop").json()
    assert st["enabled"] is False and "已立即停止" in st["halt"]
    assert c.post("/api/auto/tasks/T-009/resume").status_code == 200
    assert c.post("/api/auto/tasks/abc/resume").status_code == 400


def test_second_board_for_same_project_shows_other_instance(app_client, project, dbp):
    cfg = nx_config.Config(project=project, db=dbp, agent=None, stale_min=45, web_port=8766)
    other = web.create_app(cfg)
    with board(other, 8766) as c:
        st = c.get("/api/auto/state").json()
        assert st["owner"] is False and OTHER in st["halt"]
        r = c.post("/api/auto/on")
        assert r.status_code == 400 and OTHER in r.text
    other.state.auto.close()
    assert app_client[1].get("/api/auto/state").json()["owner"] is True


def test_endpoints_check_host_and_origin(app_client):
    app, _ = app_client
    good = "http://127.0.0.1:8765"
    for path in ("/api/auto/on", "/api/auto/off", "/api/auto/stop", "/api/auto/tasks/T-001/resume"):
        with TestClient(app, base_url=good) as c:  # 没有 Origin（其他网页的表单、脚本）
            assert c.post(path).status_code == 403
        with TestClient(app, base_url=good, headers={"Origin": "http://evil.example"}) as c:
            assert c.post(path).status_code == 403
        with TestClient(app, base_url="http://evil.example:8765", headers={"Origin": good}) as c:  # DNS 重绑定
            assert c.post(path).status_code == 403
    with TestClient(app, base_url="http://evil.example:8765") as c:
        assert c.get("/api/auto/state").status_code == 403
        assert c.get("/api/auto/logs/T-001/1-codex.log").status_code == 403
    assert app.state.auto.status()["enabled"] is False


def test_log_endpoint_serves_plain_text_only(app_client, project, dbp, monkeypatch):
    """看板自己的调度线程（打开开关时立即醒来）完成一次评审，日志从接口读。"""
    app, c = app_client
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    auto = app.state.auto
    tid = to_review(dbp, project)
    assert c.post("/api/auto/on").json()["enabled"] is True
    wait_until(lambda: status(dbp, tid) == "approve" and auto.status()["running"] is None and auto.status()["runs"] == 1,
               lambda: f"后台评审：{auto.status()}")
    r = c.get("/api/auto/logs/T-001/1-codex.log")
    assert r.status_code == 200 and "codex pass T-001" in r.text
    assert r.headers["content-type"].startswith("text/plain") and r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["content-security-policy"] == "default-src 'none'"
    assert c.get("/api/auto/state").json()["tasks"]["T-001"]["logs"] == ["1-codex.log"]
    for bad in ("T-001/1-tests.log", "T-001/state.json", "T-001/1-codex.txt", "x/1-codex.log", "T-001/1-evil.log", "T-001/..%2Fstate.json"):
        assert c.get(f"/api/auto/logs/{bad}").status_code in (400, 404), bad


def test_index_page_has_auto_panel(app_client):
    _, c = app_client
    page = c.get("/").text
    assert "自动流转" in page and "/api/auto/state" in page and "立即停止" in page and "另一个看板实例正在负责自动流转" in page


# ---------- 已完成任务的记录：折叠和清理（T-019） ----------


def to_done(dbp: Path, repo: Path) -> int:
    """一个走完全程的任务：claude 实现 → codex 评审通过 → 人工提交并标记完成（done）。"""
    git_ = Git(repo)
    tid = to_review(dbp, repo)
    nx.claim(dbp, git_, "codex", tid)
    nx.submit(dbp, git_, "codex", tid, "通过", verdict="pass")
    commit_all(repo, f"T-{tid:03d}")
    nx.mark_done(dbp, git_, tid)
    return tid


def seed_runs(auto: Auto, real: Path | None = None) -> dict:
    """T-001 已完成，T-002 在评审中，T-003 不在任务库里：三个都有日志目录、轮数和暂停记录；今天已调用 5 次。
    real：项目目录被链接重定向时它的真实位置（有的 Windows 环境不允许经目录联接建子目录，就直接在真实位置建）。"""
    st = {"day": date.today().isoformat(), "runs": 5, "rounds": {"T-001": 2, "T-002": 1, "T-003": 1},
          "paused": {"T-001": "已达上限", "T-002": "等你处理"}}
    root = real or auto.dir
    (root / "state.json").write_text(json.dumps(st), encoding="utf-8")
    for tid, n in (("T-001", 2), ("T-002", 1), ("T-003", 1)):
        (root / tid).mkdir()
        for i in range(1, n + 1):
            (root / tid / f"{i}-codex.log").write_text(f"{tid} 第 {i} 轮", encoding="utf-8")
    with auto.cond:
        assert auto._refresh()  # 看板显示的计数来自内存（每次检查、开启、继续和写入时重新读）
    return st


def snapshot(root: Path) -> dict:
    """数据目录下除锁文件以外的所有文件和内容。"""
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file() and p.name != "auto.lock"}


def dir_link(link: Path, target: Path) -> None:
    """目录链接：Windows 用目录联接（不需要管理员权限），其他系统用符号链接。"""
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


@pytest.fixture
def cleanable(app_client, project, dbp):
    """看板上：T-001 已完成，T-002 在评审中（未完成）；数据目录里有三个任务的日志和计数（见 seed_runs）。"""
    app, c = app_client
    assert to_done(dbp, project) == 1 and to_review(dbp, project) == 2
    assert status(dbp, 1) == "done" and status(dbp, 2) == "review"
    auto = app.state.auto
    return app, c, auto, seed_runs(auto)


def test_state_marks_done_tasks_and_get_has_no_side_effects(cleanable):
    """面板据 done 把已完成任务折叠起来；GET 只读：反复取状态和日志，数据目录里的文件一个字节都不变。"""
    _, c, auto, _ = cleanable
    before = snapshot(auto.dir)
    for _ in range(3):
        tasks = c.get("/api/auto/state").json()["tasks"]
        assert c.get("/api/auto/logs/T-001/1-codex.log").text == "T-001 第 1 轮"
    assert {t: (v["done"], v["rounds"], v["logs"]) for t, v in tasks.items()} == {
        "T-001": (True, 2, ["1-codex.log", "2-codex.log"]), "T-002": (False, 1, ["1-codex.log"]), "T-003": (False, 1, ["1-codex.log"])}
    assert snapshot(auto.dir) == before


def test_clean_deletes_only_done_tasks_and_keeps_rounds_and_daily_runs(cleanable):
    """只删已完成任务（T-001）的日志目录和它的轮数、暂停记录；进行中的 T-002、不在任务库里的 T-003 的日志和轮数不变，今日次数不变。"""
    _, c, auto, st = cleanable
    r = c.post("/api/auto/clean", json={"tasks": ["T-001"]})
    assert r.status_code == 200, r.text
    assert not (auto.dir / "T-001").exists() and (auto.dir / "T-002" / "1-codex.log").is_file() and (auto.dir / "T-003").is_dir()
    saved = json.loads((auto.dir / "state.json").read_text(encoding="utf-8"))
    assert saved == {"day": st["day"], "runs": 5, "rounds": {"T-002": 1, "T-003": 1}, "paused": {"T-002": "等你处理"}, "quota": {}}
    assert set(r.json()["tasks"]) == {"T-002", "T-003"} and r.json()["runs"] == 5
    assert r.json()["tasks"]["T-002"] == {"rounds": 1, "paused": "等你处理", "logs": ["1-codex.log"], "done": False}
    assert c.post("/api/auto/clean", json={"tasks": ["T-001"]}).status_code == 200  # 再清一次：已经没有了，也不出错
    assert json.loads((auto.dir / "state.json").read_text(encoding="utf-8")) == saved


@pytest.mark.parametrize("body", [
    {"tasks": ["T-002"]},  # 进行中
    {"tasks": ["T-001", "T-002"]},  # 有一个不是已完成：整个请求拒绝，T-001 也不删
    {"tasks": ["T-003"]},  # 不在任务库里
    {"tasks": []}, {}, {"tasks": "T-001"}, {"tasks": [1]}, {"tasks": ["t-001"]}, {"tasks": ["T-1"]},
    {"tasks": ["../T-001"]}, {"tasks": ["T-001/../T-002"]}, {"tasks": ["T-001\\..\\T-002"]}, {"tasks": [".."]},
])
def test_clean_rejects_anything_but_done_task_ids_and_changes_nothing(cleanable, body):
    _, c, auto, _ = cleanable
    before = snapshot(auto.dir)
    r = c.post("/api/auto/clean", json=body)
    assert r.status_code == 400 and "只能清理状态为「已完成」的任务的日志" in r.json()["error"], r.text
    assert snapshot(auto.dir) == before


@pytest.mark.host  # 要建目录联接，沙箱里没有权限
def test_clean_does_not_follow_links(cleanable, tmp_path):
    """顶层是链接（目录联接 / 符号链接）：拒绝，什么都不改，链接指向的目录完好；日志目录里面的链接只删链接本身，不删指向的文件。"""
    _, c, auto, _ = cleanable
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("不能删", encoding="utf-8")
    shutil.rmtree(auto.dir / "T-001")
    dir_link(auto.dir / "T-001", outside)
    before = snapshot(auto.dir)
    r = c.post("/api/auto/clean", json={"tasks": ["T-001"]})
    assert r.status_code == 400 and "链接或目录联接" in r.json()["error"]
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "不能删" and snapshot(auto.dir) == before
    os.unlink(auto.dir / "T-001") if os.name != "nt" else os.rmdir(auto.dir / "T-001")  # 只去掉链接本身
    (auto.dir / "T-001").mkdir()
    (auto.dir / "T-001" / "1-codex.log").write_text("日志", encoding="utf-8")
    dir_link(auto.dir / "T-001" / "inner", outside)
    assert c.post("/api/auto/clean", json={"tasks": ["T-001"]}).status_code == 200
    assert not (auto.dir / "T-001").exists() and (outside / "keep.txt").read_text(encoding="utf-8") == "不能删"


@pytest.mark.host  # 四组都要建目录联接，沙箱里没有权限
@pytest.mark.parametrize("logs", [True, False])
@pytest.mark.parametrize("level", ["auto-runs", "project"])
def test_clean_refuses_when_auto_runs_or_project_dir_is_redirected(project, dbp, nexus_data, tmp_path, level, logs):
    """数据目录下的 auto-runs 或项目目录是指向外面的链接（Windows 上是目录联接）：看板照常启动（锁和日志都落在外面），
    但任务目录解析后不在 auto-runs 里，清理整个拒绝，外面的日志、计数文件一个字节都不变，内存里的计数也不变。
    logs=False：已完成的任务没有日志目录，同样先核对解析后的位置，不会去改外面的计数。"""
    assert to_done(dbp, project) == 1
    probe = Auto(project, dbp, nexus_data, interval=None)
    link = probe.dir.parent if level == "auto-runs" else probe.dir
    probe.close()
    shutil.rmtree(link)
    outside = tmp_path / "outside"
    real = outside / probe.dir.name if level == "auto-runs" else outside  # 项目目录的真实位置
    real.mkdir(parents=True)
    dir_link(link, outside)
    auto = Auto(project, dbp, nexus_data, interval=None)
    try:
        assert auto.lockfile is not None and not auto.halt and (real / "auto.lock").is_file()
        seed_runs(auto, real)
        if not logs:
            shutil.rmtree(real / "T-001")
        before, state = snapshot(outside), json.loads(json.dumps(auto.state))
        assert any(k.endswith("T-002" + os.sep + "1-codex.log") for k in before) and any(k.endswith("state.json") for k in before)
        assert any(k.endswith("2-codex.log") for k in before) == logs and state["rounds"]["T-001"] == 2
        with pytest.raises(NexusError, match="链接或目录联接"):
            auto.clean(["T-001"])
        assert snapshot(outside) == before and auto.state == state
    finally:
        auto.close()


def test_clean_refused_on_other_instance_and_needs_host_origin(cleanable, project, dbp):
    app, _, auto, _ = cleanable
    before = snapshot(auto.dir)
    good, body = "http://127.0.0.1:8765", {"tasks": ["T-001"]}
    for kw in ({"base_url": good}, {"base_url": good, "headers": {"Origin": "http://evil.example"}},
               {"base_url": "http://evil.example:8765", "headers": {"Origin": good}}):
        # 不进 with：TestClient 的 with 会走看板的关闭流程（释放锁），这里要让原来的看板一直持有锁
        assert TestClient(app, **kw).post("/api/auto/clean", json=body).status_code == 403
    other = web.create_app(nx_config.Config(project=project, db=dbp, agent=None, stale_min=45, web_port=8766))
    with board(other, 8766) as c:
        r = c.post("/api/auto/clean", json=body)
        assert r.status_code == 400 and OTHER in r.json()["error"]
    other.state.auto.close()
    assert snapshot(auto.dir) == before


PAGE = (ROOT / "nexus" / "static" / "v5.html").read_text(encoding="utf-8")
SCRIPT = PAGE[PAGE.index("<script>"):PAGE.index("</script>")]
NODE = shutil.which("node")


def js_function(name: str) -> str:
    """从看板页面脚本里取出一个顶层函数的源码（按花括号配对）。"""
    start = SCRIPT.index(f"function {name}(")
    start -= 6 if SCRIPT[start - 6:start] == "async " else 0
    depth, i = 0, SCRIPT.index("{", SCRIPT.index(")", start))
    while True:
        depth += {"{": 1, "}": -1}.get(SCRIPT[i], 0)
        if depth == 0:
            return SCRIPT[start:i + 1]
        i += 1


def test_page_clean_uses_in_page_dialog_and_only_confirm_posts():
    """不用浏览器自带的 confirm：页面里的确认框写明将删除哪些任务的日志、无法恢复；清理请求只在「确认删除」里发。"""
    code = re.sub(r"^\s*//.*$|  // .*$", "", SCRIPT.replace(js_function("trailSteps"), ""), flags=re.M)  # 接力线里有个局部函数也叫 confirm
    assert not re.search(r"\b(confirm|alert)\(", code) and "window.confirm" not in SCRIPT
    assert code.count('"/api/auto/clean"') == 1 and 'ask("clean", () => postAction("/api/auto/clean"' in js_function("askClean")
    dialog = PAGE[PAGE.index('<dialog id="clean-dialog"'):]
    dialog = dialog[:dialog.index("</dialog>")]
    assert '<ul id="clean-list"></ul>' in dialog and "永久删除，无法恢复" in dialog and "auto-runs" in dialog
    assert ">取消</button>" in dialog and ">确认删除</button>" in dialog
    assert '$(name + "-dialog").addEventListener("cancel", cancel)' in SCRIPT  # Esc 等同取消


CLEAN_HARNESS = r"""
// 页面脚本和假 DOM 来自 v5_dom.js；请求只记下来（之后由 Python 原样发给真实看板）
const { page } = require(process.argv[2]);
const [state, auto] = JSON.parse(process.argv[3]);
const ui = page("#tasks"), b = ui.boxes, groups = b["task-groups"];
const find = (n, match) => typeof n === "string" ? [] : (match(n) ? [n] : []).concat(Array.from(n.children).flatMap((k) => find(k, match)));
const keys = (id) => find(groups, (n) => n.id === id).flatMap((n) => find(n, (k) => k.className === "task-key")).map(ui.text);
const fold = () => find(groups, (n) => n["aria-controls"] === "tasks-done")[0];
const done = () => ({ open: !find(groups, (n) => n.id === "tasks-done")[0].hidden, expanded: fold()["aria-expanded"] });
const dialog = () => ({ open: !!b["clean-dialog"].open, list: Array.from(b["clean-list"].children).map(ui.text), error: b["clean-error"].textContent });
const clean = () => ui.buttons(groups).find((x) => ui.text(x) === "清理日志").click();

(async () => {
  const out = {};
  ui.renderState(state, auto);
  out.render = { flight: keys("tasks-flight"), summary: ui.text(fold()), done: keys("tasks-done"), ...done() };
  clean();  // 只弹确认框，不发请求
  out.asked = { ...dialog(), focused: ui.focused().id, calls: ui.calls.length };
  b["clean-cancel"].click();
  await b["clean-ok"].click();  // 取消之后再点确认：什么都不发
  out.cancelled = { ...dialog(), calls: ui.calls.length };
  clean();
  ui.reply({ error: "模拟失败" }, 400);
  await b["clean-ok"].click();
  out.failed = { ...dialog(), calls: ui.calls.splice(0).length, disabled: b["clean-ok"].disabled };
  ui.reply();
  await b["clean-ok"].click();
  out.confirmed = { ...dialog(), calls: ui.calls.splice(0), toast: b.toast.textContent, refreshed: ui.refreshes() };
  fold().click();
  ui.renderState(state, auto);
  out.reopened = done();
  console.log(JSON.stringify(out));
})();
"""


@pytest.mark.skipif(NODE is None, reason="需要 node 才能直接运行页面脚本里的函数")
def test_page_folds_done_tasks_and_clean_needs_confirm(cleanable, tmp_path):
    """用真实看板返回的状态运行任务页（假 DOM，请求只记下来），再把页面发出的请求原样发给真实看板：已完成的任务默认折叠在「已完成 1」下面；
    点「清理日志」只弹确认框并列出将删除的任务，取消（之后再点确认也一样）什么请求都不发、看板上什么都没删；
    接口报错时确认框不关、显示原因；确认后只发一次 POST /api/auto/clean，请求里只有确认框列出的任务号。"""
    _, c, auto, _ = cleanable
    state = [c.get(url).json() for url in ("/api/state", "/api/auto/state")]
    before = snapshot(auto.dir)
    script = tmp_path / "page.js"
    script.write_text(CLEAN_HARNESS, encoding="utf-8")
    out = subprocess.run([NODE, str(script), str(ROOT / "tests" / "v5_dom.js"), json.dumps(state)], capture_output=True, timeout=60)
    assert out.returncode == 0, out.stderr.decode("utf-8", "replace")
    res = json.loads(out.stdout)

    assert res["render"] == {"flight": ["T-002"], "summary": "已完成 1", "done": ["T-001"], "open": False, "expanded": "false"}
    assert res["asked"] == {"open": True, "list": ["T-001（2 个日志文件）"], "error": "", "focused": "clean-cancel", "calls": 0}
    assert res["cancelled"] == {"open": False, "list": ["T-001（2 个日志文件）"], "error": "", "calls": 0}
    assert snapshot(auto.dir) == before  # 取消：看板上什么都没删
    assert res["failed"] == {"open": True, "list": ["T-001（2 个日志文件）"], "error": "清理失败：模拟失败", "calls": 1, "disabled": False}
    assert res["confirmed"] == {"open": False, "list": ["T-001（2 个日志文件）"], "error": "", "refreshed": 2,
                                "calls": [["POST", "/api/auto/clean", {"tasks": ["T-001"]}]], "toast": "已清理 1 个已完成任务的日志"}
    assert res["reopened"] == {"open": True, "expanded": "true"}  # 展开之后重画仍是展开的

    for method, url, body in res["confirmed"]["calls"]:  # 页面发出的请求，带本看板的 Origin 原样发给看板
        assert c.request(method, url, json=body).status_code == 200
    assert not (auto.dir / "T-001").exists() and (auto.dir / "T-002").is_dir() and (auto.dir / "T-003").is_dir()
