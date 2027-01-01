import asyncio
import json
import os
import shlex
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from nexus import db as nx
from nexus import hub
from nexus.tools import attach
from tests import conftest
from tests.conftest import decoys, run_tree


TEMPLATES = {"auto.toml", "auto/first.md", "auto/implement.md", "auto/review.md"}
FILES = {".mcp.json", ".codex/config.toml", ".agents/plugins/nexus-demo/plugin.json",
         ".agents/plugins/nexus-demo/mcp_config.json", "AGENTS.md", "CLAUDE.md",
         ".claude/settings.json", ".nexus/CONFIRMED.md", ".gitignore", "start-nexus.bat",
         ".nexus/chat.toml"} | {f".nexus/{f}" for f in TEMPLATES}


@pytest.fixture
def empty_repo(tmp_path):
    return conftest.empty_repo(tmp_path / "接入 demo")


def invoke_cli(project, *args):
    return subprocess.run([sys.executable, "-m", "nexus.tools.attach", str(project), *args],
                          cwd=attach.INSTALL, capture_output=True, encoding="utf-8",
                          env={**os.environ, "PYTHONIOENCODING": "utf-8"}, timeout=30)


def run_cli(project, *args):
    run = invoke_cli(project, *args)
    assert run.returncode == 0, run.stderr
    lines = run.stdout.splitlines()
    assert "提交" in lines[-2] and ".nexus/auto.toml" in lines[-2] and ".nexus/auto/" in lines[-2]
    assert "agy plugin install" in lines[-1]
    return dict(reversed(line.split(" ", 1)) for line in lines[:-2]), lines[-1]


def test_attach_creates_all_files_and_is_idempotent(empty_repo):
    project = empty_repo
    status, hint = run_cli(project)
    assert status == dict.fromkeys(FILES, "新建")
    assert (project / ".agents/plugins/nexus-demo").as_posix() in hint
    before = {name: (project / name).read_bytes() for name in FILES}
    for name in TEMPLATES:
        assert before[f".nexus/{name}"] == (attach.INSTALL / "templates" / name).read_bytes()
    for commands in tomllib.loads(before[".nexus/auto.toml"].decode())["agents"].values():  # 不写死模型名，思考强度照旧（T-155）
        for cmd in (commands[role] for role in ("implement", "review") if role in commands):
            assert "--model" not in cmd and "-m" not in cmd
            assert cmd[0] == "agy" or "model_reasoning_effort=high" in cmd or cmd[cmd.index("--effort") + 1] == "high"
    assert before[".codex/config.toml"].startswith(b"[mcp_servers.nexus]\n")
    exe = (attach.INSTALL / ".venv/Scripts/python.exe").as_posix()
    claude = json.loads(before[".mcp.json"])["mcpServers"]["nexus"]
    codex = tomllib.loads(before[".codex/config.toml"].decode())["mcp_servers"]["nexus"]
    agy = json.loads(before[".agents/plugins/nexus-demo/mcp_config.json"])["mcpServers"]["nexus"]
    for agent, server in (("claude", claude), ("codex", codex), ("agy", agy)):
        expected = {"command": exe, "args": ["-P", "-m", "nexus.mcp_server"],
                    "env": {"NEXUS_PROJECT": project.as_posix(), "NEXUS_AGENT": agent}}
        if agent == "codex":
            expected["env_vars"] = ["NEXUS_CHAT"]
        assert server == expected
    assert json.loads(before[".agents/plugins/nexus-demo/plugin.json"]) == {
        "name": "nexus-demo", "version": "1.0.0"}
    settings = json.loads(before[".claude/settings.json"])
    reference = json.loads((attach.INSTALL / "templates/claude-settings.json").read_text(encoding="utf-8"))
    assert settings["permissions"] == reference["permissions"]
    group, = settings["hooks"]["PreToolUse"]
    assert group["matcher"] == "Edit|Write|MultiEdit|NotebookEdit"
    hook, = group["hooks"]
    assert hook["type"] == "command"
    assert shlex.split(hook["command"]) == [exe, "-P", "-m", "nexus.hook_guard", "--agent", "claude",
                                            "--project", project.as_posix()]
    expected_agents = (attach.INSTALL / "templates/AGENTS.md").read_text(encoding="utf-8").replace("<项目名>", "demo")
    assert (project / "AGENTS.md").read_text(encoding="utf-8") == expected_agents
    assert "nexus-demo_nexus" in expected_agents and "先确认返回的项目名与当前工作区一致" in expected_agents
    assert before["CLAUDE.md"].decode().splitlines() == ["@AGENTS.md"]
    title, note = filter(None, before[".nexus/CONFIRMED.md"].decode().splitlines())
    assert title.startswith("# ") and "人工" in note
    assert before[".gitignore"].decode().splitlines() == ["runtime/", ".nexus/chat/", ".claude/settings.local.json"]
    assert settings["enabledMcpjsonServers"] == ["nexus"]
    cmd = f'"{exe}" -P -m nexus.web --project "{project.as_posix()}" --port '
    assert cmd + "8766\r\n" in before["start-nexus.bat"].decode()
    assert run_cli(project)[0] == dict.fromkeys(FILES, "跳过")
    assert before == {name: (project / name).read_bytes() for name in FILES}
    assert run_cli(project, "--port", "9876")[0]["start-nexus.bat"] == "合并"
    batch = (project / "start-nexus.bat").read_text(encoding="utf-8")
    assert cmd + "9876" in batch and batch.count("--port") == 1


def test_attach_works_without_claude_settings_in_install(empty_repo, tmp_path, monkeypatch):
    """安装目录里没有 .claude/settings.json 也能接入，写入的权限就是下面写明的这一份（T-124）。"""
    install = tmp_path / "install"
    shutil.copytree(attach.INSTALL / "templates", install / "templates")
    monkeypatch.setattr(attach, "INSTALL", install)
    attach.main([str(empty_repo)])
    git = ["git " + c for c in ("commit", "switch", "checkout", "branch", "reset", "stash", "merge", "rebase", "tag")]
    allow = ["mcp__nexus", "Bash(python -m pytest:*)", "PowerShell(python -m pytest:*)",
             "Bash(git diff:*)", "Bash(git show:*)", "Bash(git log:*)", "Bash(git status:*)",
             "Bash(.venv/Scripts/python.exe -m pytest:*)", "Bash(.venv/Scripts/python -m pytest:*)",
             r"PowerShell(.venv\Scripts\python.exe -m pytest:*)", r"PowerShell(.venv\Scripts\python -m pytest:*)",
             r"PowerShell(.\.venv\Scripts\python.exe -m pytest:*)", r"PowerShell(.\.venv\Scripts\python -m pytest:*)"]
    deny = [f"{shell}({c}:*)" for commands in (["git push", "gh", *git], ["codex", "claude", "agy"])
            for shell in ("Bash", "PowerShell") for c in commands]
    settings = json.loads((empty_repo / ".claude/settings.json").read_text(encoding="utf-8"))
    assert settings["permissions"] == {"allow": allow, "deny": deny}


@pytest.mark.parametrize("old,merged", [
    ({}, ["nexus"]), ({"enabledMcpjsonServers": ["other"]}, ["other", "nexus"]), ({"enabledMcpjsonServers": ["nexus", "other"]}, ["nexus", "other"])])
def test_attach_enables_nexus_server_once_and_keeps_the_rest(empty_repo, old, merged):
    """T-154：信任目录以后不再问要不要启用 nexus。已有这一项的只补上 nexus，别的设置原样保留，再接入一次什么都不改。"""
    path = empty_repo / ".claude/settings.json"
    path.parent.mkdir()
    keep = {"model": "x", "disabledMcpjsonServers": ["third"], "enableAllProjectMcpServers": False}
    path.write_text(json.dumps({**keep, **old}), encoding="utf-8")
    attach.main([str(empty_repo)])
    first = path.read_bytes()
    data = json.loads(first)
    assert data["enabledMcpjsonServers"] == merged and {k: data[k] for k in keep} == keep
    assert set(data) == {*keep, "permissions", "hooks", "enabledMcpjsonServers"}
    attach.main([str(empty_repo)])
    assert path.read_bytes() == first


def test_attach_refuses_broken_server_list(empty_repo):
    path = empty_repo / ".claude/settings.json"
    path.parent.mkdir()
    path.write_text('{"enabledMcpjsonServers": "other"}', encoding="utf-8")
    run = invoke_cli(empty_repo)
    assert run.returncode and "enabledMcpjsonServers 必须是列表" in run.stderr
    assert path.read_text(encoding="utf-8") == '{"enabledMcpjsonServers": "other"}' and not (empty_repo / ".mcp.json").exists()


def test_attach_only_fills_missing_templates(empty_repo):
    run_cli(empty_repo)
    custom = {"auto.toml": b"# local\r\n", "auto/first.md": b"", "auto/review.md": b"local", "chat.toml": b"# chat"}
    for name, content in custom.items():
        (empty_repo / ".nexus" / name).write_bytes(content)
    missing = empty_repo / ".nexus/auto/implement.md"
    missing.unlink()
    status, _ = run_cli(empty_repo)
    assert status.pop(".nexus/auto/implement.md") == "新建" and set(status.values()) == {"跳过"}
    assert missing.read_bytes() == (attach.INSTALL / "templates/auto/implement.md").read_bytes()
    assert all((empty_repo / ".nexus" / name).read_bytes() == data for name, data in custom.items())


def test_attach_merges_existing_content(empty_repo):
    project = empty_repo
    matcher = "Edit|Write|MultiEdit|NotebookEdit"
    other_hook = {"type": "command", "command": "my-check"}
    reference = json.loads((attach.INSTALL / "templates/claude-settings.json").read_text(encoding="utf-8"))["permissions"]
    shared_allow = reference["allow"][-1]
    settings = {"permissions": {"allow": ["Bash(ls:*)", shared_allow], "deny": ["Read(.env)", "Bash(gh:*)"]},
                "extra": True,
                "hooks": {"PreToolUse": [{"matcher": matcher, "hooks": [other_hook]}]}}
    original = {
        ".gitignore": "# local\r\nlogs/\r\nruntime/",
        ".claude/settings.json": json.dumps(settings),
        ".mcp.json": '{"mcpServers": {"other": {"command": "other"}, "nexus": {"timeout": 15}}}',
        ".codex/config.toml": '# comment\n[mcp_servers."nexus"]\nenv.KEEP = "mine"\n',
        ".agents/plugins/nexus-demo/plugin.json": '{"description": "keep"}\n',
        ".agents/plugins/nexus-demo/mcp_config.json": '{"mcpServers": {"other": {"command": "other"}}}\n',
        "CLAUDE.md": "My rules\n",
        "AGENTS.md": "# Project\n",
        ".nexus/CONFIRMED.md": "# Confirmed\n\n- Human decision\n",
        "start-nexus.bat": "@echo local\r\n",
    }
    for name, content in original.items():
        path = project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode())
    assert run_cli(project)[0] == {name: "跳过" if name == ".nexus/CONFIRMED.md" else "合并" if name in original else "新建"
                                  for name in FILES}
    merged = {name: (project / name).read_bytes() for name in FILES}
    assert merged[".gitignore"] == b"# local\r\nlogs/\r\nruntime/\r\n.nexus/chat/\r\n.claude/settings.local.json\r\n"
    settings = json.loads(merged[".claude/settings.json"])
    assert settings["extra"] and settings["permissions"]["deny"].count("Bash(gh:*)") == 1
    assert "Read(.env)" in settings["permissions"]["deny"]
    allow = settings["permissions"]["allow"]
    assert allow[:2] == ["Bash(ls:*)", shared_allow] and len(allow) == len(set(allow))
    assert set(allow) == {"Bash(ls:*)", "mcp__nexus", *reference["allow"]}
    assert settings["hooks"]["PreToolUse"][0]["hooks"][0] == other_hook
    servers = json.loads(merged[".mcp.json"])["mcpServers"]
    assert servers["other"] == {"command": "other"} and servers["nexus"]["timeout"] == 15
    assert json.loads(merged[".agents/plugins/nexus-demo/plugin.json"]) == {
        "description": "keep", "name": "nexus-demo", "version": "1.0.0"}
    agy_servers = json.loads(merged[".agents/plugins/nexus-demo/mcp_config.json"])["mcpServers"]
    assert agy_servers["other"] == {"command": "other"} and agy_servers["nexus"]["env"]["NEXUS_AGENT"] == "agy"
    config = merged[".codex/config.toml"].decode()
    assert "# comment" in config
    codex = tomllib.loads(config)["mcp_servers"]["nexus"]
    assert codex["env_vars"] == ["NEXUS_CHAT"]
    assert codex["env"] == {
        "KEEP": "mine", "NEXUS_PROJECT": project.as_posix(), "NEXUS_AGENT": "codex"}
    for name in ("CLAUDE.md", "AGENTS.md", ".nexus/CONFIRMED.md", "start-nexus.bat"):
        assert original[name].encode() in merged[name]
    assert run_cli(project)[0] == dict.fromkeys(FILES, "跳过")
    assert merged == {name: (project / name).read_bytes() for name in FILES}


def test_attach_normalizes_project_name_for_plugin(tmp_path):
    project = conftest.empty_repo(tmp_path / "My_App 2!")
    status, hint = run_cli(project)
    pdir = ".agents/plugins/nexus-my-app-2"
    assert status[f"{pdir}/plugin.json"] == "新建" and status[f"{pdir}/mcp_config.json"] == "新建"
    assert json.loads((project / pdir / "plugin.json").read_text(encoding="utf-8")) == {
        "name": "nexus-my-app-2", "version": "1.0.0"}
    assert "nexus-my-app-2_nexus" in (project / "AGENTS.md").read_text(encoding="utf-8")
    assert f"agy plugin install \"{(project / pdir).as_posix()}\"" in hint


def test_attach_updates_generated_service_name_in_existing_protocol(empty_repo):
    run_cli(empty_repo)
    protocol = empty_repo / "AGENTS.md"
    with protocol.open("a", encoding="utf-8") as out:
        out.write("\n自定义说明\n")

    status, _ = run_cli(empty_repo, "--name", "Another Demo")
    assert status["AGENTS.md"] == status["start-nexus.bat"] == "合并"
    text = protocol.read_text(encoding="utf-8")
    assert text.count("nexus-another-demo_nexus") == 1
    assert "nexus-demo_nexus" not in text and "自定义说明" in text
    batch = (empty_repo / "start-nexus.bat").read_text(encoding="utf-8")
    assert '--port 8766 --name "another-demo"' in batch and batch.count("--port") == 1


@pytest.mark.parametrize("folder", ["中文项目", "ＡＢ１２", "!!!"])
def test_attach_requires_ascii_name_when_directory_has_none(tmp_path, folder):
    project = conftest.empty_repo(tmp_path / folder)
    for args in ((), ("--name", "中文")):
        run = invoke_cli(project, *args)
        assert run.returncode == 1
        assert "ASCII 字母或数字" in run.stderr and "--name" in run.stderr
        assert {path.name for path in project.iterdir()} == {".git"}

    status, hint = run_cli(project, "--name", "Demo App 2!")
    pdir = ".agents/plugins/nexus-demo-app-2"
    assert status[f"{pdir}/plugin.json"] == "新建"
    assert json.loads((project / pdir / "plugin.json").read_text(encoding="utf-8"))["name"] == "nexus-demo-app-2"
    agy = json.loads((project / pdir / "mcp_config.json").read_text(encoding="utf-8"))["mcpServers"]["nexus"]
    assert agy["env"]["NEXUS_PROJECT"] == project.as_posix()
    assert "nexus-demo-app-2_nexus" in (project / "AGENTS.md").read_text(encoding="utf-8")
    assert hint.endswith(f'agy plugin install "{(project / pdir).as_posix()}"')

    assert run_cli(project, "--name", "Demo App 2!")[0] == dict.fromkeys(status, "跳过")
    assert run_cli(project, "--name", "Demo App 2!", "--port", "9876")[0]["start-nexus.bat"] == "合并"
    batch = (project / "start-nexus.bat").read_text(encoding="utf-8")
    assert '--port 9876 --name "demo-app-2"' in batch and batch.count("--port") == 1


def test_invalid_root_and_conflict_write_nothing(empty_repo):
    child = empty_repo / "subdir"
    child.mkdir()
    with pytest.raises(ValueError, match="Git 仓库根目录"):
        attach.attach(child, 8766)
    assert not list(child.iterdir())
    config = empty_repo / ".codex/config.toml"
    config.parent.mkdir()
    content = '[mcp_servers.nexus]\ncommand = "mine"\n'
    config.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match="config.toml.*冲突"):
        attach.attach(empty_repo, 8766)
    assert config.read_text(encoding="utf-8") == content
    assert not (empty_repo / ".mcp.json").exists()


def test_reattach_preserves_existing_codex_env_vars(empty_repo):
    project = empty_repo
    config = project / ".codex/config.toml"
    config.parent.mkdir()
    original = (
        'model = "example"\r\n[mcp_servers.other]\r\ncommand = "other"\r\nenv_vars = ["OTHER"]\r\n'
        '[mcp_servers.nexus]\r\n'
        f'command = {json.dumps(attach.PYTHON)}\r\nargs = ["-P", "-m","nexus.mcp_server"]\r\n'
        'env_vars = [\r\n    "KEEP", # user comment\r\n    { name = "LOCAL", source = "local" },\r\n]\r\n'
        '[mcp_servers.nexus.env]\r\n'
        f'NEXUS_PROJECT = {json.dumps(project.as_posix(), ensure_ascii=False)}\r\nNEXUS_AGENT = "codex"\r\n'
    )
    config.write_bytes(original.encode())
    assert run_cli(project)[0][".codex/config.toml"] == "合并"
    updated = config.read_bytes()
    expected = tomllib.loads(original)
    expected["mcp_servers"]["nexus"]["env_vars"].insert(0, "NEXUS_CHAT")
    assert tomllib.loads(updated.decode()) == expected
    assert updated.replace(b'"NEXUS_CHAT", ', b"", 1) == original.encode()
    assert run_cli(project)[0][".codex/config.toml"] == "跳过"
    assert config.read_bytes() == updated


def test_codex_inline_table_keeps_other_servers_and_comment():
    old = 'mcp_servers = { other = { command = "other" } } # user comment\n'
    server = {"command": "python", "args": ["-P", "-m", "nexus.mcp_server"],
              "env": {"NEXUS_AGENT": "codex"}, "env_vars": ["NEXUS_CHAT"]}
    updated = attach.codex_config(old, server)
    assert tomllib.loads(updated) == {"mcp_servers": {"other": {"command": "other"}, "nexus": server}}
    assert "# user comment" in updated
    assert attach.codex_config(updated, server) == updated


@pytest.mark.parametrize("entry", ['"NEXUS_CHAT"', '{ name = "NEXUS_CHAT" }',
                                  '{ name = "NEXUS_CHAT", source = "local" }'])
def test_codex_keeps_existing_local_forwarding(entry):
    old = f'[mcp_servers.nexus]\nenv_vars = ["KEEP", {entry}] # user comment\n'
    assert attach.codex_config(old, {"env_vars": ["NEXUS_CHAT"]}) == old


@pytest.mark.host  # 要建目录联接，沙箱里没有权限，只会跳过
def test_link_to_external_directory_is_rejected(empty_repo, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    link = empty_repo / ".codex"
    if os.name == "nt":
        import _winapi
        try:
            _winapi.CreateJunction(str(outside), str(link))
        except PermissionError:
            pytest.skip("当前账户无创建目录联接的权限")
    else:
        link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="链接"):
        attach.attach(empty_repo, 8766)
    assert not list(outside.iterdir())
    assert not (empty_repo / ".mcp.json").exists()


# ---------- -P：不加载目标项目里的同名文件；旧配置升级（T-093） ----------

AGY = ".agents/plugins/nexus-demo/mcp_config.json"
UPGRADED = {".mcp.json", ".codex/config.toml", AGY, ".claude/settings.json", "start-nexus.bat"}


def snapshot(project):
    return {p.relative_to(project).as_posix(): p.read_bytes() for p in project.rglob("*")
            if p.is_file() and ".git" not in p.relative_to(project).parts}


def attach_legacy(project):
    """接入后去掉五个文件里的 -P，得到旧版本生成的内容；返回新版本应有的内容。"""
    attach.attach(project, 8766)
    current = snapshot(project)
    for name in UPGRADED:
        legacy = current[name].decode("utf-8")
        for new, old in (('          "-P",\n', ""), ('        "-P",\n', ""), ('["-P", ', "["), (" -P -m nexus.", " -m nexus.")):
            legacy = legacy.replace(new, old)
        assert "-P" not in legacy, name
        (project / name).write_bytes(legacy.encode("utf-8"))
    return current


def edit(path, old, new):
    text = path.read_bytes().decode("utf-8")
    assert text.count(old) == 1, text
    path.write_bytes(text.replace(old, new).encode("utf-8"))


@pytest.fixture
def decoyed(empty_repo, monkeypatch):
    """已接入、路径含空格和中文、放了同名文件的项目；生成的命令改用运行测试的 python。"""
    for key in ("PYTHONSAFEPATH", "NEXUS_DB", "NEXUS_CHAT"):  # PYTHONPATH 指向当前这份代码（conftest），排在当前目录之后
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(attach, "PYTHON", Path(sys.executable).as_posix())
    attach.attach(empty_repo, 8766)
    marker = decoys(empty_repo)
    # 对照：不带 -P 时确实会加载项目里的 nexus/
    run = subprocess.run([sys.executable, "-m", "nexus.hook_guard"], cwd=empty_repo, capture_output=True, timeout=30)
    assert run.returncode and marker.read_text() == "nexus "
    marker.unlink()
    return empty_repo, marker


async def list_tasks(server, cwd):
    env = {**server["env"], "PYTHONPATH": str(conftest.ROOT)}  # MCP 客户端不会带上 PYTHONPATH：写明用当前这份代码（T-098）
    params = StdioServerParameters(command=server["command"], args=server["args"], env=env, cwd=str(cwd))
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        return (await session.call_tool("list_tasks", {})).content[0].text


def test_generated_mcp_servers_ignore_project_modules(decoyed):
    project, marker = decoyed
    servers = {"claude": json.loads((project / ".mcp.json").read_text(encoding="utf-8"))["mcpServers"],
               "codex": tomllib.loads((project / ".codex/config.toml").read_text(encoding="utf-8"))["mcp_servers"],
               "agy": json.loads((project / AGY).read_text(encoding="utf-8"))["mcpServers"]}
    for agent, entry in servers.items():
        text = asyncio.run(asyncio.wait_for(list_tasks(entry["nexus"], project), 60))
        assert f"项目={project.name} 身份={agent}" in text
    assert not marker.exists()


def test_generated_hook_ignores_project_modules(decoyed):
    project, marker = decoyed
    (project / "runtime").mkdir()
    nx.init_db(project / "runtime/nexus.db")
    settings = json.loads((project / ".claude/settings.json").read_text(encoding="utf-8"))
    command = settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    run = subprocess.run(shlex.split(command), cwd=project, input=b"{}", capture_output=True, timeout=30)
    assert (run.returncode, run.stdout, run.stderr) == (0, b"", b"")  # 放行：真正的 hook 读到了任务库
    assert not marker.exists()


@pytest.mark.skipif(os.name != "nt", reason="start-nexus.bat 只在 Windows 上运行")
def test_generated_launcher_ignores_project_modules(decoyed, nexus_data):
    project, marker = decoyed
    with hub.board_lock(nexus_data, project):  # 占住看板锁：真正的看板加载完就退出，不监听端口
        run = run_tree(["cmd", "/d", "/c", ".\\start-nexus.bat"], 60, cwd=project, stdin=subprocess.DEVNULL,
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert "这个项目已有看板在运行" in run.stderr.decode("utf-8"), run.stderr
    assert not marker.exists()


@pytest.mark.parametrize("python", [None, "C:/Program Files/nexus 100%/python.exe"])
def test_legacy_files_are_upgraded_once(empty_repo, monkeypatch, capsys, python):
    if python:
        monkeypatch.setattr(attach, "PYTHON", python)
    current = attach_legacy(empty_repo)
    for changed in (UPGRADED, set()):  # 第一次升级五个文件，第二次什么都不改
        capsys.readouterr()
        attach.attach(empty_repo, 8766)
        merged = {line.split(" ", 1)[1] for line in capsys.readouterr().out.splitlines() if line.startswith("合并 ")}
        assert merged == changed
        assert snapshot(empty_repo) == current


def test_upgrade_keeps_other_content(empty_repo):
    current = attach_legacy(empty_repo)
    config, settings, batch = (empty_repo / f for f in (".codex/config.toml", ".claude/settings.json", "start-nexus.bat"))
    # 最早的版本没有 env_vars；注释和其他服务原样保留
    edit(config, 'env_vars = ["NEXUS_CHAT"]\n',
         '# mine\n\n[mcp_servers.other]\ncommand = "other"\nargs = ["-m", "nexus.mcp_server"]\n')
    data = json.loads(settings.read_text(encoding="utf-8"))
    data["hooks"]["PreToolUse"][0]["hooks"].insert(0, {"type": "command", "command": "my-check"})
    settings.write_text(json.dumps(data), encoding="utf-8")
    batch.write_bytes(b"@echo before\r\n" + batch.read_bytes() + b"@echo after\r\n")

    attach.attach(empty_repo, 8766)
    text = config.read_text(encoding="utf-8")
    expected = tomllib.loads(current[".codex/config.toml"].decode("utf-8"))["mcp_servers"]
    assert "# mine" in text and tomllib.loads(text)["mcp_servers"] == {
        **expected, "other": {"command": "other", "args": ["-m", "nexus.mcp_server"]}}
    hook, = json.loads(current[".claude/settings.json"])["hooks"]["PreToolUse"][0]["hooks"]
    group, = json.loads(settings.read_text(encoding="utf-8"))["hooks"]["PreToolUse"]
    assert group["hooks"] == [{"type": "command", "command": "my-check"}, hook]
    assert batch.read_bytes() == b"@echo before\r\n" + current["start-nexus.bat"] + b"@echo after\r\n"
    after = snapshot(empty_repo)
    attach.attach(empty_repo, 8766)
    assert snapshot(empty_repo) == after


@pytest.mark.parametrize("name, old, new", [
    (".mcp.json", '"command": ', '"timeout": 15, "command": '),
    (".codex/config.toml", "env_vars = [", "startup_timeout_sec = 20\nenv_vars = ["),
    (".codex/config.toml", "env_vars = [", 'env_vars = ["KEEP", '),
    (AGY, '"nexus.mcp_server"', '"nexus.mcp_server", "--debug"'),
    (".claude/settings.json", '"type": "command"', '"type": "command", "timeout": 5'),
    (".claude/settings.json", "Edit|Write|MultiEdit|NotebookEdit", "Edit|Write"),
    (".claude/settings.json", "-m nexus.hook_guard", '-m \\"nexus.hook_guard\\"'),  # 以下都是等价写法
    (".claude/settings.json", "-m nexus.hook_guard", "'-m' 'nexus.hook_guard'"),
    (".claude/settings.json", "-m nexus.hook_guard", "-um nexus.hook_guard"),
    ("start-nexus.bat", "--port 8766", "--port 8766 --db D:/x.db"),
    ("start-nexus.bat", "-m nexus.web", '-m "nexus.web"'),
    ("start-nexus.bat", "-m nexus.web", '"-m" nexus.web'),
    ("start-nexus.bat", "-m nexus.web", "-mnexus.web"),
    ("start-nexus.bat", "-m nexus.web", "-m ^\r\n  nexus.web"),
])
def test_modified_legacy_file_conflicts_and_writes_nothing(empty_repo, name, old, new):
    attach_legacy(empty_repo)
    edit(empty_repo / name, old, new)
    (empty_repo / "CLAUDE.md").unlink()  # 其余文件本来都有要写的内容
    before = snapshot(empty_repo)
    with pytest.raises(ValueError, match=f"{name}.*冲突"):
        attach.attach(empty_repo, 8766)
    assert snapshot(empty_repo) == before


@pytest.mark.parametrize("command, safe", [
    ('"C:/my dir/python.exe" -P -m "nexus.web" --port 1', True),
    ("python -u -P -X dev -m nexus.web", True),
    ("python -Pm nexus.web", True),
    ("python -uP ^\n -m nexus.web", True),
    ("python -m nexus.webhook_other", True),
    ("python -m other.nexus.web", True),
    ('"C:/a -P b/python.exe" -m nexus.web', False),  # 路径或别的命令里的 -P 不算
    ("tool -P & python -m nexus.web", False),
    ("python -P -m nexus.web\npython -X dev -m 'nexus.web'", False),
    ('cmd /c "python -m nexus.web"', False),
])
def test_reject_unsafe_recognizes_equivalent_commands(command, safe):
    if safe:
        attach.reject_unsafe(command, "nexus.web")
    else:
        with pytest.raises(ValueError, match="冲突"):
            attach.reject_unsafe(command, "nexus.web")
