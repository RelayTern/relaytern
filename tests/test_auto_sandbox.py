"""T-123：[tests] 写了 sandbox = true 的项目，自动调起的 Claude 做实现时只放行沙箱里的测试命令，并禁用 .claude 设置里放行 pytest 的规则。
没写的项目、评审、Codex 和群聊的启动参数、提示词和环境都和以前一样。

三家 CLI 是假的（沿用 test_auto.py），只看收到的参数。命令本身见 test_sandbox_test.py。
"""

from __future__ import annotations

import json
import os
import subprocess
import tomllib
from pathlib import Path

import pytest

from nexus import exe
from nexus.auto import checks
from nexus.chat import agents, config as chat
from nexus.tools import sandbox_test

from .conftest import git
from .test_auto import TEMPLATES, calls, draft_command, fake_clis, make, project, review_args, status  # noqa: F401
from .test_auto_new_dir import FIRST, MCP, allowed, on_main, path  # noqa: F401
from .test_auto_start import first_md, new  # noqa: F401
from .test_checks import REVIEW, REWORK, edit_tests, enable_tests, paused, real_test_process  # noqa: F401
from .test_checks_sandbox import add
from .test_prepare import ON, put_flow

RULES = ["Bash(python -m pytest:*)", "PowerShell(.venv\\Scripts\\python.exe -m pytest:*)", "Bash(uv run PyTest:*)"]
OTHERS = ["mcp__nexus", "Bash(git diff:*)", "Read(tests/pytest.ini)", "Bash(npm test:*)"]
PLACE = """

以下由 Nexus 按这个任务的实际情况补充，和上文不一致时以这里为准：
- 工作目录：{dir}（分支 task/T-001）。这个任务在自己的目录里做，上文说的「项目目录」「项目根目录」都指它，你已经在这里启动。
- 只在工作目录里读写文件和运行命令（评审时仍然只读）。主目录 {main} 里的同名文件不是这个任务的，不要读写。
{venv}- 这里的 git 命令可能被 CLI 的沙箱挡住（.git 在主目录里）。挡住时不要申请提权，改用 nexus 的 claim_task(task_id="T-001", path="改动清单里的路径", page=1) 看完整改动（只读）。
"""
VENV = "- 工作目录里没有 .venv。运行测试时当前目录用工作目录，程序用主目录的绝对路径：{python}\n"


def python(root: Path) -> Path:
    return root / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def settings(project: Path, *rules, name: str = "settings.json", commit: bool = True) -> None:  # noqa: F811
    (project / ".claude" / name).write_text(json.dumps({"permissions": {"allow": list(rules)}}), encoding="utf-8")
    if commit:
        git(project, "commit", "-q", "--no-verify", "-m", "settings", "--", f".claude/{name}")


def prompt(role: str, project: Path, path: Path, venv: str, extra: str = "", no: int = 1) -> str:  # noqa: F811
    text = (TEMPLATES / "auto" / f"{role}.md").read_text(encoding="utf-8")
    for key, value in {"task": "T-001", "round": no, "max_rounds": 3, "project": "repo"}.items():
        text = text.replace(f"{{{key}}}", str(value))
    return text.rstrip("\n") + PLACE.format(dir=path, main=project.resolve(), venv=venv) + extra


@pytest.fixture
def install(monkeypatch, tmp_path) -> Path:
    """Nexus 装在别处：提示词和规则用 Nexus 自己的 Python，不是项目主目录的。"""
    monkeypatch.setattr(exe, "INSTALL", tmp_path / "nexus")
    return tmp_path / "nexus"


@pytest.fixture
def boxed(project, make, install):  # noqa: F811
    """启用了任务目录、写了 sandbox = true、.claude/settings.json 放行了 pytest 的项目。"""
    settings(project, *RULES, *OTHERS)
    put_flow(project, ON)
    enable_tests(project, "pass")
    add(project, "sandbox = true")
    return make


# ---------- Claude 做实现：写了 sandbox = true ----------


def test_boxed_claude_gets_only_the_sandbox_command(boxed, project, path, install, tmp_path, monkeypatch, nexus_data):  # noqa: F811
    """完整的启动参数和提示词，第一次实现和返工都一样。"""
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    auto = boxed()
    new(auto)
    assert [auto.tick(), auto.tick(), auto.tick()] == [FIRST, REVIEW, REWORK]
    first, _, rework = calls(tmp_path)
    native = str(python(install))
    bash, shell = (f"{p} -P -m nexus.tools.sandbox_test" for p in (native.replace(os.sep, "/"), native))
    assert first["args"] == rework["args"] == [
        *draft_command("claude", "implement")[1:], *MCP, "--allowedTools", f"Bash({bash}:*)", f"PowerShell({shell}:*)", "--disallowedTools", *RULES]
    hint = ("- 工作目录里没有 .venv。测试只能在沙箱里运行，当前目录用工作目录。只有这两种写法不用批准（照抄，不加引号，后面接测试文件和 pytest 参数）："
            f"Bash 里 {bash}，PowerShell 里 {shell}。别处写的 python -m pytest 在这里用不了。\n"
            "- 退出码是 90 到 93、最后一行以「[nexus 沙箱]」开头，表示测试没有运行或没有跑完，不是测试失败：不要换别的方式再试，在提交说明里写明原因。\n")
    assert first["prompt"] == prompt("first", project, path, "", hint)
    assert rework["prompt"] == prompt("implement", project, path, "", hint, 2)
    assert "NEXUS_DATA_DIR" in first["env"] and str(python(project.resolve())) not in first["prompt"] + rework["prompt"]
    assert sandbox_test.MARK in hint and {90, 91, 92, 93} == set(sandbox_test.CODES.values())  # 提示词里写的和命令实际用的一致


def test_rules_from_every_settings_file_are_disabled(boxed, project, tmp_path):  # noqa: F811
    """主目录里没提交的 settings.local.json，Claude 在任务目录里也可能读到。"""
    settings(project, RULES[0], "PowerShell(pytest:*)", name="settings.local.json", commit=False)
    auto = boxed()
    new(auto)
    assert auto.tick() == FIRST
    args = calls(tmp_path)[0]["args"]
    assert args[args.index("--disallowedTools") + 1:] == [*RULES, "PowerShell(pytest:*)"]


def test_no_pytest_rules_means_nothing_to_disable(boxed, project, tmp_path):  # noqa: F811
    settings(project, *OTHERS)
    auto = boxed()
    new(auto)
    assert auto.tick() == FIRST and "--disallowedTools" not in calls(tmp_path)[0]["args"] and "--allowedTools" in calls(tmp_path)[0]["args"]


def test_task_in_main_directory_may_not_run_tests(boxed, project, dbp, tmp_path):  # noqa: F811
    """没启用任务目录：沙箱里的命令在主目录里用不了，照样禁用原来的规则，不退回没有沙箱的方式。"""
    put_flow(project, "[flow]\nworktree = false\n")
    auto = boxed()
    new(auto)
    assert auto.tick() == FIRST and status(dbp, 1) == "review"
    [call] = calls(tmp_path)
    assert call["args"] == [*draft_command("claude", "implement")[1:], *MCP, "--disallowedTools", *RULES]
    assert call["prompt"].endswith(checks.NO_TESTS) and "nexus.tools" not in call["prompt"]


def test_install_path_needing_quotes_still_disables(boxed, project, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setattr(exe, "INSTALL", tmp_path / "my nexus")
    auto = boxed()
    new(auto)
    assert auto.tick() == FIRST
    [call] = calls(tmp_path)
    assert call["args"] == [*draft_command("claude", "implement")[1:], *MCP, "--disallowedTools", *RULES]
    assert call["prompt"].endswith(checks.NO_TESTS) and "python.exe" not in call["prompt"]


@pytest.mark.parametrize("text,why", [
    ("{", "读不了"), ('{"permissions": []}', "读不了"), ('{"permissions": {"allow": [1]}}', "读不了"),
    ('{"permissions": {"allow": ["Bash(pytest & calc)"]}}', "特殊字符"), ('{"permissions": {"allow": ["Bash(pytest %PATH%)"]}}', "特殊字符")])
def test_unusable_settings_pause_instead_of_running(boxed, project, dbp, tmp_path, text, why):  # noqa: F811
    """不知道要禁用什么，就不调起。"""
    (project / ".claude" / "settings.json").write_text(text, encoding="utf-8")
    git(project, "commit", "-q", "--no-verify", "-m", "settings", "--", ".claude/settings.json")
    auto = boxed()
    new(auto)
    assert auto.tick() is None and calls(tmp_path) == [] and status(dbp, 1) == "todo"
    assert paused(auto).startswith("没有调起 Claude：") and why in paused(auto) and auto.enabled and auto.status()["runs"] == 0


@pytest.mark.parametrize("was", ["sandbox = true", "sandbox = false"])
@pytest.mark.parametrize("bad", ['sandbox = "yes"', "sandbox = "], ids=["格式不对", "不是 TOML"])
def test_unreadable_tests_config_pauses_instead_of_running(project, make, install, dbp, tmp_path, was, bad):  # noqa: F811
    """打开开关以后 [tests] 被改坏并提交：不看打开时读到的，不调起，也就不会放行没有沙箱的 pytest。"""
    settings(project, *RULES)
    put_flow(project, ON)
    enable_tests(project, "pass")
    add(project, was)
    auto = make()
    edit_tests(project, was, bad)
    new(auto)
    assert [auto.tick(), auto.tick()] == [None, None] and calls(tmp_path) == [] and status(dbp, 1) == "todo"
    assert paused(auto).startswith("没有调起 Claude：读不了这个任务的 [tests]") and ".nexus/auto.toml" in paused(auto)
    assert auto.enabled and auto.status()["runs"] == 0


def test_uses_committed_config_like_full_tests(boxed, project, tmp_path):  # noqa: F811
    """打开开关以后才提交的 sandbox = true 也算（和全量测试一样，T-120）。"""
    edit_tests(project, "sandbox = true\n", "")
    auto = boxed()
    add(project, "sandbox = true")
    new(auto)
    assert not auto.settings.tests.sandbox and auto.tick() == FIRST and "nexus.tools.sandbox_test" in " ".join(calls(tmp_path)[0]["args"])


# ---------- 照旧的 ----------


@pytest.mark.parametrize("line", [None, "sandbox = false"])
def test_project_without_sandbox_is_unchanged(project, path, make, install, tmp_path, monkeypatch, line):  # noqa: F811
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    settings(project, *RULES, *OTHERS)
    put_flow(project, ON)
    enable_tests(project, "pass")
    if line:
        add(project, line)
    auto = make()
    new(auto)
    assert [auto.tick(), auto.tick(), auto.tick()] == [FIRST, REVIEW, REWORK]
    first, _, rework = calls(tmp_path)
    assert first["args"] == rework["args"] == [*draft_command("claude", "implement")[1:], *MCP, *allowed(project)]
    native = str(python(project.resolve()))
    hint = ("- 只有这两种写法不用批准（照抄，不加引号，后面接测试文件和参数）："
            f"Bash 里 {native.replace(os.sep, '/')} -m pytest，PowerShell 里 {native} -m pytest\n")
    assert first["prompt"] == prompt("first", project, path, VENV.format(python=native), hint)
    assert rework["prompt"] == prompt("implement", project, path, VENV.format(python=native), hint, 2)
    assert "NEXUS_DATA_DIR" not in first["env"] + rework["env"]


def test_codex_and_reviewers_are_unchanged(boxed, project, path, tmp_path, monkeypatch):  # noqa: F811
    """写了 sandbox = true 的项目里，Codex 实现、Claude 评审、Codex 评审的参数、提示词和环境。"""
    monkeypatch.setenv("FAKE_AUTO_CODEX", "submit")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "fail")
    auto = boxed()
    new(auto, "codex")
    assert [auto.tick(), auto.tick(), auto.tick()] == ["codex first T-001", "claude review T-001", "codex implement T-001"]
    first, review, rework = calls(tmp_path)
    assert first["args"] == rework["args"] == draft_command("codex", "implement")[1:] and review["args"] == [*review_args(), *MCP]
    venv = VENV.format(python=python(project.resolve()))
    assert [c["prompt"] for c in (first, review, rework)] == [
        prompt("first", project, path, venv), prompt("review", project, path, venv), prompt("implement", project, path, venv, no=2)]
    assert "NEXUS_DATA_DIR" not in first["env"] + review["env"] + rework["env"]


def test_codex_reviewer_is_unchanged(boxed, project, path, tmp_path):  # noqa: F811
    auto = boxed()
    new(auto)
    assert [auto.tick(), auto.tick()] == [FIRST, REVIEW]
    review = calls(tmp_path)[1]
    assert review["args"] == draft_command("codex", "review")[1:] and "NEXUS_DATA_DIR" not in review["env"]
    assert review["prompt"] == prompt("review", project, path, VENV.format(python=python(project.resolve())))


@pytest.mark.parametrize("kind", ["project", "general"])
def test_chat_launch_is_unchanged(tmp_path, monkeypatch, kind):
    """群聊的参数只来自 chat.toml（Claude 另补两个禁用工具，T-117），仅 Claude 设置压缩窗口，不传沙箱变量。"""
    data, seen = tomllib.loads(chat.DEFAULT.read_text(encoding="utf-8")), []
    monkeypatch.setattr(agents, "Tree", lambda *a: seen.append(a) or pytest.fail("只看参数"))
    for key, member in chat.parse(data, kind).members.items():
        with pytest.raises(pytest.fail.Exception):
            agents.invoke(member, "hi", tmp_path)
        argv, cwd, stdin, *rest = seen.pop()
        want = [a.replace("{prompt}", "hi") for a in data["members"][key]["command" if kind == "project" else "general_command"]]
        if key == "claude":
            at = want.index("Bash") + 1
            want[at:at] = ["PowerShell", "Monitor"]
            assert rest.pop() == {"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "200000"}
        assert (argv, cwd, rest) == (want, tmp_path, [True]) and stdin in (subprocess.PIPE, subprocess.DEVNULL)
