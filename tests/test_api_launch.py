"""用 API 接入启动命令行工具和「试一下」（T-141，nexus/api.py 的 launch、attempt）。claude 和 codex 都用 tests/fake_api_cli.py 代替，真实地启动进程。"""

import dataclasses
import json
import os
import sys
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from nexus import api, compat
from nexus import db as nx
from nexus.chat import agents, config
from tests.conftest import board
from tests.test_api import CLAUDE, CODEX, OTHER, SECRET, cipher, error, files, make, owner  # noqa: F401  fixture
from tests.test_auth import app  # noqa: F401  fixture
from tests.test_keys import events

FAKE = Path(__file__).with_name("fake_api_cli.py")
POLICY = "shell_environment_policy.ignore_default_excludes="
GOOD, BAD = f"-c {POLICY}false features list", f"-c {POLICY}nexus features list"
DENIED = ["--disallowedTools", "Edit", "Write", "NotebookEdit", "Bash", *config.ALSO_DENIED]
EXTRA = {"ANTHROPIC_API_KEY", "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB", "CODEX_API_KEY", "CODEX_HOME",
         "ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN", "NEXUS_COMPAT_KEY", *compat.MODELS}  # 第二行只有填了接口地址才有（T-143）
DEFAULT = tomllib.loads(config.DEFAULT.read_text(encoding="utf-8"))


def lines(*objects: dict) -> str:
    return "".join(json.dumps(o, ensure_ascii=False) + "\n" for o in objects)


def claude_says(text: str, bad: bool = False) -> str:
    return lines({"type": "result", "is_error": bad, "result": text, "total_cost_usd": 0.0123,
                  "usage": {"input_tokens": 10, "cache_read_input_tokens": 5, "output_tokens": 3}})


def codex_says(text: str) -> str:
    return lines({"type": "item.completed", "item": {"type": "agent_message", "text": text}},
                 {"type": "turn.completed", "usage": {"input_tokens": 1000, "cached_input_tokens": 400, "output_tokens": 10}})


@pytest.fixture
def pc(app, tmp_path, monkeypatch, cipher):  # noqa: F811
    """PATH 最前面是假的 claude 和 codex。用户目录、Claude 的配置目录和 Program Files 都换成空的临时目录：测试从不读真的设置文件。"""
    home, user, programs = tmp_path / "bin", tmp_path / "user", tmp_path / "programs"
    for folder in (home, user, programs):
        folder.mkdir()
    for name in ("claude", "codex"):
        path = home / (f"{name}.cmd" if os.name == "nt" else name)
        line = f'"{sys.executable}" -I "{FAKE}" "{home}" {name} '
        path.write_text(f"@{line}%*\n" if os.name == "nt" else f'#!/bin/sh\nexec {line}"$@"\n', encoding="mbcs" if os.name == "nt" else "utf-8")
        path.chmod(0o755)
    monkeypatch.setenv("PATH", str(home), prepend=os.pathsep)
    for name in ("USERPROFILE", "HOME"):
        monkeypatch.setenv(name, str(user))
    monkeypatch.setenv("PROGRAMFILES", str(programs))
    for name in ("CLAUDE_CONFIG_DIR", "NO_PROXY", *EXTRA):
        monkeypatch.delenv(name, raising=False)
    for name in ("HTTP_PROXY", "HTTPS_PROXY"):  # 真的代理地址里可能有密码，不能进假程序的记录
        monkeypatch.setenv(name, "http://proxy.invalid:1")
    plan = {"claude": {"--version": [0, "2.1.251 (Claude Code)\n", ""], "run": [0, claude_says("成功"), ""]},
            "codex": {"--version": [0, "codex-cli 0.180.0\n", ""], GOOD: [0, "shell_tool stable true\n", ""],
                      BAD: [1, "", "Error: invalid type: string \"nexus\", expected a boolean\n"], "run": [0, codex_says("成功"), ""],
                      "auth": "Bearer {KEY}"}}

    def save() -> None:
        (home / "plan.json").write_text(json.dumps(plan), encoding="utf-8")

    def calls(name: str) -> list[SimpleNamespace]:
        log = home / f"{name}.log"
        return [SimpleNamespace(**json.loads(line)) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []

    save()
    assert Path(agents.locate("claude")[0]).parent == home and Path(agents.locate("codex")[0]).parent == home  # 绝不会启动真的
    return SimpleNamespace(client=board(app), home=home, user=user, programs=programs, plan=plan, save=save, calls=calls)


def attempt(pc, body: dict, status: int = 200) -> dict:
    made = make(pc.client, body)
    pc.save()
    r = pc.client.post(f"/api/connections/{made}/try")
    assert r.status_code == status and SECRET not in r.text and OTHER not in r.text, r.text
    return r.json()


def local(call) -> bool:  # 核对认不认放密钥的变量的那次：接口是本机的假接口
    return "ping" in call.args and any(a.startswith("model_providers.nexus.base_url=http://127.0.0.1:") for a in call.args)


def runs(pc, name: str) -> list:  # 真正调用模型的那些，不含核对时运行的
    return [c for c in pc.calls(name) if c.args[0] in ("-p", "exec") and not local(c)]


# ---------- 验收标准 1：环境变量和参数 ----------


def test_claude_gets_the_key_only_in_its_environment(pc, nexus_data, dbp):
    assert attempt(pc, {**CLAUDE, "model": "claude-x"}) | {"duration_ms": 0} == {
        "ok": True, "text": "成功", "usage": {"input_tokens": 15, "output_tokens": 3, "cost_usd": 0.0123}, "cost_usd": 0.0123, "duration_ms": 0}
    version, run = pc.calls("claude")
    assert run.env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "200000"
    assert version.args == ["--version"] and not EXTRA & version.env.keys()  # 核对时不带密钥
    assert run.args == ["--model", "claude-x", "-p", "--output-format", "json", "--permission-mode", "default", *DENIED, "--strict-mcp-config",
                        "--effort", "high", "--tools", "WebSearch", "WebFetch", "--safe-mode", "--no-session-persistence",
                        "--max-budget-usd", "2.5000"]  # 今天还剩的额度（T-142）
    assert {k: run.env[k] for k in EXTRA & run.env.keys()} == {"ANTHROPIC_API_KEY": OTHER, "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1"}
    assert run.files == [] and "只回复两个字：成功" in run.stdin
    assert Path(run.cwd).name == "work" and nexus_data.resolve() in Path(run.cwd).resolve().parents
    assert OTHER not in str(pc.calls("claude")[0]) + str(run.args) + run.stdin
    assert not list((nexus_data / "api").glob("try-*"))  # 用完就删
    assert [(e["action"], e["detail"]) for e in events(dbp)][-1] == ("api_try", "试一下 API 接入「Anthropic」")


def test_codex_gets_the_key_an_empty_home_and_the_policy(pc, nexus_data):
    r = attempt(pc, CODEX)
    assert (r["ok"], r["text"], r["usage"]) == (True, "成功", {"input_tokens": 1000, "cached_input_tokens": 400, "output_tokens": 10})
    assert r["cost_usd"] == pytest.approx((600 * 1.25 + 400 * 0.125 + 10 * 10) / 1_000_000)
    *checks, probe, run = pc.calls("codex")
    assert [" ".join(c.args) for c in checks] == ["--version", GOOD, BAD]
    assert local(probe) and not local(run) and probe.args[0] == "exec" and probe.args[probe.args.index("--sandbox") + 1] == "read-only"
    assert probe.env["CODEX_API_KEY"].startswith("nexus-") and SECRET not in str(probe)  # 随机的假密钥
    assert probe.env["NO_PROXY"] == "127.0.0.1" and "NO_PROXY" not in run.env  # 只有核对那次不走代理
    assert probe.env["CODEX_HOME"] == run.env["CODEX_HOME"]
    assert run.args == ["exec", "--model", CODEX["model"], "--json", "--sandbox", "read-only", "--skip-git-repo-check", "--ephemeral",
                        "-c", "model_reasoning_effort=high", "-c", "web_search=live", "-c", "project_doc_max_bytes=0",
                        "--disable", "plugins", "--disable", "apps", "--disable", "shell_tool", "--disable", "skill_search", "-", "-c", POLICY + "false"]
    for c in checks:
        assert not (EXTRA - {"CODEX_HOME"}) & c.env.keys() and SECRET not in str(c)
    assert run.env["CODEX_API_KEY"] == SECRET and "ANTHROPIC_API_KEY" not in run.env and SECRET not in str(run.args) + run.stdin
    assert {c.env["CODEX_HOME"] for c in (*checks, run)} == {run.env["CODEX_HOME"]} and run.codex_home == run.files == []
    assert nexus_data.resolve() in Path(run.env["CODEX_HOME"]).resolve().parents and not list((nexus_data / "api").glob("try-*"))


@pytest.mark.parametrize("configured", ["", "old-model"])
def test_without_a_model_name_the_configured_one_is_kept(pc, app, configured):  # noqa: F811
    """接入里没填模型名：配置里写了就用写的，没写就不带 --model（T-155）。"""
    for name in ("claude", "codex"):
        command = list(DEFAULT["members"][name]["general_command"])  # 前两个是 claude -p、codex exec
        app.state.chat.raw["members"][name]["general_command"] = command[:2] + ["--model", configured] * bool(configured) + command[2:]
    attempt(pc, {**CODEX, "model": ""})
    attempt(pc, CLAUDE)
    for name in ("claude", "codex"):
        args = runs(pc, name)[0].args
        assert args.count("--model") == bool(configured) and (not configured or args[args.index("--model") + 1] == configured)


@pytest.mark.parametrize("command, want", [
    (("claude", "-p", "--model=old", "--effort", "high"), ("claude", "--model", "new", "-p", "--effort", "high")),
    (("claude", "--model", "old", "-p"), ("claude", "--model", "new", "-p")),
    (("claude", "-p"), ("claude", "--model", "new", "-p")),
    (("codex", "exec", "-m", "old", "--json", "-"), ("codex", "exec", "--model", "new", "--json", "-")),
    (("codex", "exec", "--json", "--model", "old", "-"), ("codex", "exec", "--model", "new", "--json", "-")),
])
def test_model_is_replaced_however_it_was_written(command, want):
    assert config._with_model(command, "new") == want


def test_readonly_check_is_not_relaxed(pc, app):  # noqa: F811
    """追加的参数写在配置里照样不允许；配置里的命令不合格时不用它，换成默认的只读命令。"""
    command = tuple(DEFAULT["members"]["codex"]["general_command"])
    assert config.readonly_problem("codex", command, "general") is None
    assert config.readonly_problem("codex", (*command[:-1], "-c", POLICY + "false", "-"), "general")
    app.state.chat.raw["members"]["codex"]["general_command"] = [*command[:-1], "--full-auto", "-"]
    assert attempt(pc, CODEX)["ok"]
    [run] = runs(pc, "codex")
    assert "--full-auto" not in run.args and run.args[run.args.index("--sandbox") + 1] == "read-only"


def test_member_missing_in_the_chat_config_falls_back_to_the_default(pc, app):  # noqa: F811
    del app.state.chat.raw["members"]["codex"]
    assert attempt(pc, CODEX)["ok"]


# ---------- 验收标准 2：不能安全启动时不启动 ----------


@pytest.mark.parametrize("body, change, says", [
    (CLAUDE, {"--version": [0, "2.1.250 (Claude Code)\n", ""]}, ("Claude Code 的版本是 2.1.250，太旧，没有启动", "至少要 2.1.251", "请先升级")),
    (CLAUDE, {"--version": [0, "1.9.999\n", ""]}, ("1.9.999，太旧",)),
    (CLAUDE, {"--version": [0, "unknown\n", ""]}, ("版本认不出来，没有启动", "2.1.251")),
    (CLAUDE, {"--version": [1, "2.1.300\n", ""]}, ("版本认不出来，没有启动",)),
    (CODEX, {"--version": [0, "codex-cli 0.179.9\n", ""]}, ("Codex 的版本是 0.179.9，太旧，没有启动", "至少要 0.180.0")),
    (CODEX, {GOOD: [2, "", "error: unexpected argument"]}, (f"不能确认这个版本的 Codex（0.180.0）支持 {POLICY[:-1]}", "没有启动")),
    (CODEX, {BAD: [0, "shell_tool stable true\n", ""]}, (f"支持 {POLICY[:-1]}", "没有启动")),  # 不认识的配置项被忽略了
    # 版本够新、认识上面的配置项，但 codex exec 不用 CODEX_API_KEY：不带登录信息，或者带的是别的
    (CODEX, {"auth": None}, ("不能确认这个版本的 Codex（0.180.0）支持 CODEX_API_KEY", "codex exec 没有用它", "没有启动", "请先升级")),
    (CODEX, {"auth": "Bearer other"}, ("支持 CODEX_API_KEY", "没有启动")),
    (CODEX, {"auth": False}, ("支持 CODEX_API_KEY", "没有启动")),  # 没有发请求就退出了：不能当作支持
], ids=["claude-old", "claude-major", "claude-unknown", "claude-fails", "codex-old", "codex-refuses", "codex-ignores", "codex-no-key", "codex-other-key", "codex-no-request"])
def test_unsupported_version_is_not_started(pc, dbp, nexus_data, body, change, says):
    pc.plan[body["cli"]] |= change
    text = attempt(pc, body, 400)["error"]
    assert all(s in text for s in says), text
    assert not runs(pc, body["cli"]) and not events(dbp, "api_try") and not list((nexus_data / "api").glob("try-*"))
    assert not [c for c in pc.calls(body["cli"]) if SECRET in str(c) or OTHER in str(c)]  # 真的密钥没有给过任何一次启动


def test_newer_versions_are_fine(pc):
    pc.plan["claude"]["--version"] = [0, "2.2.0 (Claude Code)\n", ""]
    pc.plan["codex"]["--version"] = [0, "codex-cli 1.0.0\n", ""]
    assert attempt(pc, CLAUDE)["ok"] and attempt(pc, CODEX)["ok"]


def test_missing_command_and_stuck_check_are_explained(pc, monkeypatch):
    monkeypatch.setattr(api, "CHECK_SEC", 2)
    pc.plan["claude"]["--version"] = [0, "", "", "slow"]
    assert "启动 Claude Code 之前的核对没有做完（Timeout），没有启动" in attempt(pc, CLAUDE, 400)["error"]
    monkeypatch.setattr(agents, "locate", lambda name, untrusted=(): (None, None))
    assert "找不到 codex 命令，请先安装 Codex。没有启动" in attempt(pc, CODEX, 400)["error"]
    assert not runs(pc, "claude") and not pc.calls("codex")


VALUE = "value-that-must-not-show"


@pytest.mark.parametrize("name", ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL", "ANTHROPIC_CUSTOM_HEADERS", "anthropic_api_key",
                                  "CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"])
def test_settings_that_change_the_login_stop_it(pc, name):
    (pc.user / ".claude").mkdir()
    path = pc.user / ".claude" / "settings.json"
    path.write_text(json.dumps({"env": {"FOO": "1", name: VALUE}}), encoding="utf-8")
    text = attempt(pc, CLAUDE, 400)["error"]
    assert str(path) in text and f"env 里写了 {name}，" in text and "没有启动，请先从文件里去掉" in text and VALUE not in text and "FOO" not in text
    assert not runs(pc, "claude")


@pytest.mark.parametrize("file", ["settings.json", "settings.local.json"])
def test_settings_of_the_board_project_stop_it(pc, app, dbp, nexus_data, file):  # noqa: F811
    """「试一下」在空目录里运行，也要看这个看板的项目里的两个设置文件。"""
    path = app.state.chat.project / ".claude" / file
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"env": {"FOO": VALUE, "ANTHROPIC_BASE_URL": VALUE}}), encoding="utf-8")
    text = attempt(pc, CLAUDE, 400)["error"]
    assert str(path) in text and "env 里写了 ANTHROPIC_BASE_URL，" in text and "没有启动，请先从文件里去掉" in text and VALUE not in text and "FOO" not in text
    assert [c.args for c in pc.calls("claude")] == [["--version"]] and OTHER not in str(pc.calls("claude"))  # 带密钥的一次都没有启动
    assert not events(dbp, "api_try") and not list((nexus_data / "api").glob("try-*"))
    path.write_text(json.dumps({"env": {"FOO": VALUE}}), encoding="utf-8")
    [run] = runs(pc, "claude") if attempt(pc, {**CLAUDE, "name": "再试"})["ok"] else []
    assert Path(run.cwd).name == "work" and run.files == []  # 去掉以后能启动，还是在空目录里


def test_every_settings_file_is_checked(pc, tmp_path, monkeypatch):
    cwd, home, other, project = tmp_path / "cwd", tmp_path / "codex-home", tmp_path / "other", tmp_path / "board"
    managed = pc.programs / "ClaudeCode"
    start = lambda: api.launch("claude", OTHER, cwd, home, project, tmp_path / "install")  # noqa: E731
    assert start() == ({"ANTHROPIC_API_KEY": OTHER, "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1"}, ())
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(other))
    for path in (other / "settings.json", cwd / ".claude" / "settings.json", cwd / ".claude" / "settings.local.json",
                 project / ".claude" / "settings.json", project / ".claude" / "settings.local.json",
                 managed / "managed-settings.json", managed / "managed-settings.d" / "10-login.json"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\ufeff" + json.dumps({"env": {"ANTHROPIC_BASE_URL": VALUE, "ANTHROPIC_AUTH_TOKEN": VALUE}}), encoding="utf-8")
        with pytest.raises(nx.NexusError, match="ANTHROPIC_BASE_URL、ANTHROPIC_AUTH_TOKEN") as e:
            start()
        assert str(path) in str(e.value) and VALUE not in str(e.value)
        path.write_text(f'{{"env": {{"ANTHROPIC_API_KEY": "{VALUE}"', encoding="utf-8")  # 写了一半
        with pytest.raises(nx.NexusError, match="读不了 Claude Code 的设置文件") as e:
            start()
        assert str(path) in str(e.value) and VALUE not in str(e.value) and e.value.__suppress_context__
        path.unlink()
    path = other / "settings.json"
    for harmless in ({}, [], {"env": None}, {"env": "ANTHROPIC_API_KEY"}, {"env": {"FOO": {"ANTHROPIC_API_KEY": 1}}}, {"hooks": {"ANTHROPIC_API_KEY": "x"}},
                     {"env": {"ANTHROPIC_MODEL": "x", "MY_ANTHROPIC_API_KEY": "x"}}):
        path.write_text(json.dumps(harmless), encoding="utf-8")
        assert start()[0]["ANTHROPIC_API_KEY"] == OTHER, harmless


def test_codex_does_not_look_at_claude_settings(pc):
    (pc.user / ".claude").mkdir()
    (pc.user / ".claude" / "settings.json").write_text('{"env": {"ANTHROPIC_API_KEY": "x"}}', encoding="utf-8")
    assert attempt(pc, CODEX)["ok"]


# ---------- 验收标准 3：没有用 API 接入的调用不变 ----------


def test_calls_without_a_connection_are_unchanged(pc, tmp_path, monkeypatch):
    outside = "test-key-" + "Hb2" * 9 + "-0000"  # 不是任何接入的密钥
    for name in ("ANTHROPIC_API_KEY", "CODEX_API_KEY", "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"):
        monkeypatch.setenv(name, outside)  # 看板自己的环境里有也不带过去
    pc.plan["claude"]["run"][1], pc.plan["codex"]["run"][1] = claude_says(f"原文 {outside}"), codex_says(f"原文 {outside}")
    pc.save()
    cwd = tmp_path / "plain"
    cwd.mkdir()

    def call(kind: str, name: str):
        member, trees = config.parse(DEFAULT, kind).members[name], []
        assert member.model == "" and member.extra == ()
        res = agents.invoke(member, "你好", cwd, lambda make: trees.append(make()) or trees[-1])
        assert res.text == f"原文 {outside}" and outside.encode() in trees[0].output[0]  # 没有用接入时，输出一个字都不改
        return pc.calls(name)[-1]

    def check() -> None:
        for kind, field in (("project", "command"), ("general", "general_command")):
            for name in ("claude", "codex"):
                args = DEFAULT["members"][name][field][1:]
                if name == "claude":  # 原来就会补上的禁用工具（T-117）
                    i = args.index("Bash") + 1
                    args = args[:i] + list(config.ALSO_DENIED) + args[i:]
                got = call(kind, name)
                assert got.args == args and got.stdin == "你好"
                want = {k.upper(): v for k, v in agents.child_env(True).items() if k.upper() != "PROGRAMFILES"}  # Windows 启动进程时自己改回真实的值
                assert {k: v for k, v in got.env.items() if k in want} == want
                assert not EXTRA & got.env.keys() and outside not in str(got.env)

    check()
    assert attempt(pc, CLAUDE)["ok"] and attempt(pc, CODEX)["ok"]
    check()  # 试过以后也一样


# ---------- 验收标准 4：结果看得懂 ----------


@pytest.mark.parametrize("body, run, reason, detail", [
    (CLAUDE, [1, claude_says("Invalid API key · Fix external API key", True), ""], "密钥错误", "Invalid API key"),
    (CLAUDE, [1, claude_says('Failed to authenticate. API Error: 401 {"type":"error","error":{"type":"authentication_error"}}', True), ""], "密钥错误", "401"),
    (CLAUDE, [1, claude_says("Credit balance is too low", True), ""], "余额不足", "Credit balance"),
    (CLAUDE, [1, claude_says("There's an issue with the selected model (x). It may not exist or you may not have access to it.", True), ""], "模型名不对", "selected model"),
    (CODEX, [1, lines({"type": "error", "message": "unexpected status 401 Unauthorized: Incorrect API key provided: {KEY}."}), ""], "密钥错误", "（密钥已隐藏）"),
    (CODEX, [1, lines({"type": "turn.failed", "error": {"message": "You exceeded your current quota, please check your plan and billing details."}}), ""],
     "余额不足", "current quota"),
    (CODEX, [1, lines({"type": "error", "message": "The model `x` does not exist or you do not have access to it."}), ""], "模型名不对", "does not exist"),
    (CLAUDE, [3, "", "boom"], "没有成功，原因见下面的原文", "退出码 3"),
    (CODEX, [0, "", ""], "没有成功，原因见下面的原文", "没有返回内容"),
], ids=["claude-key", "claude-401", "claude-balance", "claude-model", "codex-key", "codex-balance", "codex-model", "other", "empty"])
def test_failures_have_a_readable_reason(pc, nexus_data, body, run, reason, detail):
    pc.plan[body["cli"]]["run"] = run
    r = attempt(pc, body)
    assert set(r) == {"ok", "reason", "detail"} and not r["ok"] and r["reason"].startswith(reason) and detail in r["detail"], r
    assert not list((nexus_data / "api").glob("try-*"))
    pc.plan[body["cli"]]["run"] = [0, claude_says("成功") if body is CLAUDE else codex_says("成功"), ""]
    assert attempt(pc, {**body, "name": "再试"})["ok"]  # 失败以后还能再试


def test_timeout_is_explained(pc, nexus_data, monkeypatch):
    monkeypatch.setattr(api, "TRY_SEC", 3)
    pc.plan["claude"]["run"] = [0, "{KEY}", "{KEY}", "slow"]
    r = attempt(pc, CLAUDE)
    assert not r["ok"] and r["reason"].startswith("超时：") and "可能已经产生费用" in r["reason"] and "超过 3 秒没有完成" in r["detail"]
    assert not list((nexus_data / "api").glob("try-*"))


def test_only_one_at_a_time(pc, app, dbp):  # noqa: F811
    made, lock = make(pc.client, CLAUDE), app.state.api.trying
    with lock:
        assert "正在试一个 API 接入" in error(pc.client.post(f"/api/connections/{made}/try"))
        assert not pc.calls("claude") and not events(dbp, "api_try")
    assert pc.client.post(f"/api/connections/{made}/try").json()["ok"]


def test_not_started_when_the_event_cannot_be_written(pc, app, monkeypatch):  # noqa: F811
    def broken(action, detail):
        raise nx.NexusError("任务库写不了")

    made = make(pc.client, CLAUDE)
    monkeypatch.setattr(app.state.api, "record", broken)
    assert "任务库写不了" in error(pc.client.post(f"/api/connections/{made}/try")) and not runs(pc, "claude")


def test_unreadable_key_and_bad_number(pc, monkeypatch):
    made = make(pc.client, CLAUDE)
    assert pc.client.post("/api/connections/x/try").status_code == 422
    monkeypatch.setattr(api, "WINDOWS", False)
    assert "这个密钥现在解不开" in error(pc.client.post(f"/api/connections/{made}/try")) and not pc.calls("claude")


# ---------- 验收标准 5：输出里的密钥 ----------


def test_key_in_the_output_is_removed_before_anything_is_kept(pc, app, nexus_data, dbp, repo, capfd, caplog):  # noqa: F811
    for body, says in ((CLAUDE, claude_says), (CODEX, codex_says)):
        for n, run in enumerate([[0, says("答 {KEY} 完"), "err {KEY}"], [0, says("答 X 完").replace("X", "{ESCAPED}"), ""], [1, "{KEY}", "{KEY}"],
                                 [1, lines({"type": "error", "message": "M"}).replace("M", "{ESCAPED}") + claude_says("M", True).replace("M", "{ESCAPED}"), "{KEY}"]]):
            pc.plan[body["cli"]]["run"] = run
            r = attempt(pc, {**body, "name": f"{body['cli']} {n}"})
            assert r["ok"] == (n < 2) and agents.HIDDEN in (r["text"] if r["ok"] else r["detail"]), r
    replies = [pc.client.get(p).text for p in ("/api/connections", "/api/state", "/api/security/overview", "/api/chat/state", "/api/auto/state")]
    printed = capfd.readouterr()
    for key in (SECRET, OTHER):
        assert key not in "".join(replies) + str(events(dbp)) + printed.out + printed.err + caplog.text
        assert not [p for p in files(nexus_data, dbp.parent, repo) if key.encode() in p.read_bytes()]


@pytest.mark.parametrize("slow", [False, True], ids=["finished", "timeout"])
def test_full_output_kept_for_logs_has_no_key(pc, tmp_path, slow):
    """tree.output 是自动流转写日志用的完整输出：正常结束和超时都已经去掉密钥。"""
    pc.plan["claude"]["run"] = [0, claude_says("{KEY}"), "{KEY}", *(["slow"] if slow else [])]
    pc.save()
    member, trees = dataclasses.replace(config.parse(DEFAULT, "general").members["claude"], timeout_sec=3 if slow else 60), []
    (cwd := tmp_path / "work").mkdir()
    call = lambda: agents.invoke(member, "x", cwd, lambda make: trees.append(make()) or trees[-1], env={"ANTHROPIC_API_KEY": SECRET})  # noqa: E731
    if slow:
        with pytest.raises(agents.CliError, match="没有完成"):
            call()
    else:
        assert call().text == agents.HIDDEN
    for out in trees[0].output:
        assert SECRET.encode() not in out and agents.HIDDEN.encode() in out


def test_key_with_json_special_characters_is_removed():
    key = 'ab"cd\\ef' * 3
    env = {"CODEX_API_KEY": key}
    assert agents.hide(env, json.dumps({"x": key})) == json.dumps({"x": "K"}).replace("K", agents.HIDDEN)
    assert agents.hide(env, f"<{key}>".encode()) == f"<{agents.HIDDEN}>".encode()
    for none in (None, {}, {"CODEX_API_KEY": ""}, {"NEXUS_DATA_DIR": "x"}):
        assert agents.hide(none, "x abc") == "x abc" and agents.hide(none, b"x abc") == b"x abc"
