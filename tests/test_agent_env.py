"""T-030：agent CLI 子进程的环境变量白名单（群聊和自动流转都由 agents.Tree 启动，走同一个 child_env）。"""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from nexus.chat import agents
from nexus.chat.agents import ENV_KEEP  # 导入时的原始白名单（conftest 在每个测试里给 agents.ENV_KEEP 加上了 FAKE_*）

SECRETS = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN",
           "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "AWS_SECRET_ACCESS_KEY", "XXX_SECRET", "MY_PASSWORD")
REQUIRED = ("PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
            "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "COMMONPROGRAMFILES",
            "USERNAME", "USERDOMAIN", "COMPUTERNAME", "OS", "PROCESSOR_ARCHITECTURE", "NUMBER_OF_PROCESSORS", "LANG", "LC_ALL",
            "PYTHONUTF8", "PYTHONIOENCODING", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "CODEX_HOME", "CLAUDE_CONFIG_DIR")
PROBE = ("CODEX_HOME", "HTTPS_PROXY", "NEXUS_CHAT")  # 测试自己设的变量：探针只输出这些的值，其余只输出变量名（不把真实代理等配置带进测试输出）
DUMP = ("import json, os, sys; probe = set(sys.argv[1:]); "
        "sys.stdout.write(json.dumps({k: (v if k.upper() in probe else '') for k, v in os.environ.items()}))")


@pytest.fixture
def real_keep(monkeypatch):
    monkeypatch.setattr(agents, "ENV_KEEP", ENV_KEEP)


def upper(env: dict[str, str]) -> dict[str, str]:
    return {k.upper(): v for k, v in env.items()}


def test_whitelist_covers_spec():
    assert set(REQUIRED) <= ENV_KEEP and all(k == k.upper() for k in ENV_KEEP)
    assert not set(SECRETS) & ENV_KEEP and "NEXUS_CHAT" not in ENV_KEEP


@pytest.mark.parametrize("chat", [True, False])
def test_child_env_keeps_only_whitelist(real_keep, monkeypatch, chat):
    for name in SECRETS:
        monkeypatch.setenv(name, "secret-for-test")
    monkeypatch.setenv("NEXUS_CHAT", "board-value")  # 看板进程里的 NEXUS_CHAT 不带过去，只有群聊设成 1
    for name in sorted(ENV_KEEP):
        monkeypatch.setenv(name, f"value-of-{name}")  # 白名单里的变量原样传入
    env = upper(agents.child_env(chat))
    assert not set(env) & set(SECRETS)
    assert {k: v for k, v in env.items() if k != "NEXUS_CHAT"} == {k: f"value-of-{k}" for k in ENV_KEEP}
    assert env.get("NEXUS_CHAT") == ("1" if chat else None)


def test_child_env_names_case_insensitive(real_keep, monkeypatch):
    monkeypatch.setenv("Http_Proxy", "http://proxy.invalid:8080")
    monkeypatch.setenv("No_Proxy", "localhost")
    env = upper(agents.child_env(False))
    assert env["HTTP_PROXY"] == "http://proxy.invalid:8080" and env["NO_PROXY"] == "localhost"


def test_cli_config_dirs_only_when_set(real_keep, monkeypatch):
    for name in ("CODEX_HOME", "CLAUDE_CONFIG_DIR"):
        monkeypatch.delenv(name, raising=False)
    env = upper(agents.child_env(False))
    assert not {"CODEX_HOME", "CLAUDE_CONFIG_DIR"} & set(env)


@pytest.mark.parametrize("chat", [True, False])  # True：群聊；False：自动流转（review / implement）
def test_spawned_process_env(real_keep, monkeypatch, tmp_path, chat):
    """真实启动子进程（同一个 Tree 入口）：密钥类变量不在子进程环境里，白名单里的变量原样传入。"""
    for name in SECRETS:
        monkeypatch.setenv(name, "secret-for-test")
    monkeypatch.setenv("NEXUS_CHAT", "board-value")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex-home"))
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:8080")
    tree = agents.Tree([sys.executable, "-c", DUMP, *PROBE], tmp_path, subprocess.DEVNULL, chat)
    try:
        out, err = tree.proc.communicate(timeout=30)
    finally:
        tree.close()
    assert tree.proc.returncode == 0, err.decode("utf-8", "replace")
    env = upper(json.loads(out))
    assert not set(env) & set(SECRETS) and "secret-for-test" not in out.decode("utf-8")
    assert env["CODEX_HOME"] == str(tmp_path / "codex-home") and env["HTTPS_PROXY"] == "http://proxy.invalid:8080"
    assert env.get("NEXUS_CHAT") == ("1" if chat else None)
    assert {k for k in env if not k.startswith("=")} - {"NEXUS_CHAT"} <= ENV_KEEP  # 「=C:」这类是 Windows 的当前目录记录，不是变量
