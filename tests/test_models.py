"""实际的模型名（T-143，nexus/calls.py）：任务、群聊和调用记录里写明每次用的模型；两家用了同一个模型时提示，不阻止。

沿用 test_spend.py 的假 CLI；接口地址怎么核对、怎么启动在 test_compat.py。"""

import json
import sys

import pytest

from nexus import api, calls as calls_log, spend
from nexus import db as nx
from nexus.chat import agents, config as chat_config
from nexus.chat.runner import Runner
from nexus.chat.store import Store
from tests.conftest import git
from tests.test_api import app, cipher, owner  # noqa: F401  fixture
from tests.test_api import make as add
from tests.test_api_launch import DEFAULT
from tests.test_auto import FIXED, calls, draft_command, fake_clis, make, project, to_review  # noqa: F401  fixture
from tests.test_chat import FAKE as FAKE_CHAT, ai, fake_data, settle
from tests.test_compat import MODEL, TO_CLAUDE, TO_CODEX, URL, USD, USED
from tests.test_spend import REAL_TREE, chat, chat_cwd, pay, rows  # noqa: F401  fixture


def test_damaged_connection_is_not_started(pay, tmp_path):  # noqa: F811
    made = pay.store.add({**TO_CODEX, "name": "兼容"})["connections"][-1]["id"]
    pay.store.use({"cli": "codex", "connection": made})
    assert pay.state()["problem"] == ""
    for change, why in (("base_url='http://a.example'", "接口地址或模型名不对"), (f"base_url='{URL}', model=''", "接口地址或模型名不对"), ("model='m', cached=NULL", "单价缺失")):
        pay.sql(f"UPDATE connections SET {change} WHERE id=?", made)
        assert why in pay.state()["problem"]
        with pytest.raises(nx.NexusError, match=why):
            spend.start(pay.root, "codex", "general", 5, tmp_path, tmp_path, tmp_path, "x")
    assert pay.launched == []


@pytest.fixture
def both(pay, monkeypatch):  # noqa: F811
    """两家都改用接口地址，填同一个模型。given 是每次启动前拿到的（哪一家，地址，模型名）。"""
    given, real = [], api.launch
    monkeypatch.setattr(api, "launch", lambda cli, *args: given.append((cli, *args[-2:])) or real(cli, *args))
    monkeypatch.setenv("FAKE_AUTO_USAGE_CLAUDE", json.dumps(USED))
    for body, model in ((TO_CLAUDE, MODEL), (TO_CODEX, "coder-7b")):  # 一家写成 Vendor/coder-7b，一家写成 coder-7b
        made = pay.store.add({**body, "name": f"兼容 {body['cli']}", "model": model})["connections"][-1]["id"]
        pay.store.use({"cli": body["cli"], "connection": made})
    pay.given = given
    return pay


def test_tasks_show_the_real_models_and_warn_when_they_are_the_same(both, make, project, dbp, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    auto, running = make(), []
    real = calls_log.note
    monkeypatch.setattr(calls_log, "note", lambda *args: running.append(auto.board_status()["running"]) or real(*args))
    to_review(dbp, project)
    assert auto.tick() == "codex review T-001"
    assert auto.board_status()["tasks"]["T-001"]["same_model"] is False  # 还没有自动实现过
    assert auto.tick() == "claude implement T-001"  # 只提示，不阻止
    assert both.given == [("codex", URL, "coder-7b"), ("claude", URL, MODEL)]
    assert [(r["agent"], r["model"]) for r in running] == [("codex", "coder-7b"), ("claude", MODEL)]
    state = auto.board_status()
    task = state["tasks"]["T-001"]
    assert state["same_model"] is True and {a: state["api"][a]["model"] for a in state["api"]} == {"claude": MODEL, "codex": "coder-7b"}
    assert task["models"] == {"review": {"agent": "codex", "model": "coder-7b"}, "implement": {"agent": "claude", "model": MODEL}} and task["same_model"] is True
    assert task["calls"] == {"1-codex.log": [f"「兼容 codex」· 约 ${USD:.4f} · 模型 coder-7b"], "2-claude.log": [f"「兼容 claude」· 约 ${USD:.4f} · 模型 {MODEL}"]}
    assert [r["usd"] for r in rows(both.root)] == [pytest.approx(USD)] * 2  # Claude 报告的 99 美元没有用
    assert all(c["args"][c["args"].index("--model") + 1] in (MODEL, "coder-7b") and "--max-budget-usd" not in c["args"] for c in calls(tmp_path))
    both.use("codex", False)
    assert auto.board_status()["same_model"] is False  # 一家改回会员登录


@pytest.mark.parametrize("kind", ["project", "general"])
def test_chat_shows_the_real_model(both, chat_cwd, tmp_path, monkeypatch, kind):  # noqa: F811
    monkeypatch.setattr(agents, "Tree", lambda argv, cwd, stdin, chat=True, *env: REAL_TREE([sys.executable, FAKE_CHAT, *argv], cwd, stdin, chat, *env))
    r = chat(both, chat_cwd, tmp_path, kind)
    assert {k: spend.model(both.root, m) for k, m in r.cfg.members.items() if k != "agy"} == {"claude": MODEL, "codex": "coder-7b"}
    r.post("@Codex @Claude 你好", mode="relay")
    said = ai(settle(r))
    assert {m["from"]: m["model"] for m in said} == {"claude": MODEL, "codex": "coder-7b"}
    cost = next(m for m in said if m["from"] == "claude")["usage"]["cost_usd"]
    assert cost == pytest.approx((10 * 1.25 + 5 * 0.125 + 3 * 10) / 1e6)  # 按单价算，不是它报告的 0.01
    both.use("codex", False)
    r.post("@Codex 你好")
    assert ai(settle(r))[-1]["model"] == calls_log.model_of(r.cfg.members["codex"].command) == spend.model(both.root, r.cfg.members["codex"])


def test_members_list_has_the_model(owner, cipher):  # noqa: F811
    model = lambda: {m["key"]: m["model"] for m in owner.get("/api/chat/state").json()["members"]}  # noqa: E731
    default = {k: calls_log.model_of(tuple(DEFAULT["members"][k]["command"])) for k in ("claude", "codex")}
    assert default.items() <= model().items() and not any(default.values())  # 没写模型名（T-155），页面显示「默认模型」
    owner.post("/api/connections/use", json={"cli": "claude", "connection": add(owner, TO_CLAUDE)})
    assert model().items() >= {"claude": MODEL, "codex": default["codex"]}.items()


@pytest.mark.parametrize("command, want", [
    (("claude", "-p", "--model", "a"), "a"), (("codex", "exec", "-m", "b", "-"), "b"), (("codex", "--model=c"), "c"), (("claude", "-p"), ""), (("claude", "--model"), ""), ((), "")])
def test_model_name_comes_from_the_command(command, want):
    assert calls_log.model_of(command) == want


# ---------- 不写死模型名（T-155） ----------

OLD = {"claude": "claude-opus-5-5", "codex": "gpt-6.3-astra", "agy": "gemini-4-neon-high"}  # T-155 以前的初稿里写着的


def with_models(command: list[str]) -> list[str]:
    """T-155 以前的初稿里的命令：模型名写在同样的位置。"""
    at = next(i for i, a in enumerate(command) if a in ("--effort", "-c", "-p={prompt}"))
    return [*command[:at], "--model", OLD[command[0]], *command[at:]]


@pytest.mark.parametrize("reported", ["", "real-model"])
@pytest.mark.parametrize("old", [True, False])
def test_auto_with_and_without_model_names(make, project, dbp, tmp_path, monkeypatch, old, reported):  # noqa: F811
    """写了模型名的旧配置：参数和记录都和以前一样，不看结果里报告的。没写的：命令里没有模型名，读得到实际的就记实际的。"""
    if old:
        path = project / ".nexus" / "auto.toml"
        text = path.read_text(encoding="utf-8")
        for agent, before in (("claude", '"--effort", "high"]'), ("codex", '"-c", "model_reasoning_effort'), ("agy", '"-p={prompt}"]')):
            assert before in text
            text = text.replace(before, f'"--model", "{OLD[agent]}", {before}')
        path.write_text(text, encoding="utf-8")
        git(project, "commit", "-q", "--no-verify", "-m", "models", "--", ".nexus/auto.toml")
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    if reported:
        monkeypatch.setenv("FAKE_AUTO_MODEL", reported)
    auto = make()
    to_review(dbp, project)
    assert auto.tick() == "codex review T-001" and auto.tick() == "claude implement T-001"
    codex, claude = calls(tmp_path)
    if old:
        assert codex["args"] == ["exec", "--json", "--sandbox", "read-only", "--model", "gpt-6.3-astra", "-c", "model_reasoning_effort=high",
                                 "-c", "mcp_servers.nexus.default_tools_approval_mode=approve", "-"]
        assert claude["args"] == ["-p", "--output-format", "stream-json", "--verbose", "--permission-mode", "acceptEdits", "--strict-mcp-config",
                                  "--model", "claude-opus-5-5", "--effort", "high", *FIXED]
    else:
        assert codex["args"] == draft_command("codex", "review")[1:] and claude["args"] == draft_command("claude", "implement")[1:] + FIXED
        assert not any("--model" in a or "-m" == a for c in (codex, claude) for a in c["args"])
    used = {"codex": OLD["codex"], "claude": OLD["claude"]} if old else {"codex": "", "claude": reported}
    task = auto.board_status()["tasks"]["T-001"]
    assert task["models"] == {"review": {"agent": "codex", "model": used["codex"]}, "implement": {"agent": "claude", "model": used["claude"]}}
    label = lambda model: f"会员登录 · 模型 {model}" if model else "会员登录 · 默认模型"  # noqa: E731
    assert task["calls"] == {"1-codex.log": [label(used["codex"])], "2-claude.log": [label(used["claude"])]} and task["same_model"] is False


@pytest.mark.parametrize("kind", ["project", "general"])
@pytest.mark.parametrize("old", [True, False])
def test_chat_with_and_without_model_names(tmp_path, monkeypatch, kind, old):
    seen, data = [], fake_data()
    if old:
        for member in data["members"].values():
            member.update({k: with_models(member[k]) for k in ("command", "general_command")})
    monkeypatch.setattr(agents, "Tree", lambda argv, cwd, stdin, chat=True, *env: seen.append(argv) or REAL_TREE([sys.executable, FAKE_CHAT, *argv], cwd, stdin, chat, *env))
    r = Runner(chat_config.parse(data, kind), Store(tmp_path / "chat" / "x.jsonl"), tmp_path, (tmp_path, tmp_path))
    r.post("@Claude @Codex @Antigravity 实际模型", mode="relay")
    said = {m["from"]: m["model"] for m in ai(settle(r))}
    assert said == (OLD if old else {"claude": "real-model", "codex": "", "agy": ""})
    assert {argv[0]: calls_log.model_of(tuple(argv)) for argv in seen} == (OLD if old else dict.fromkeys(OLD, ""))


INIT = {"type": "system", "subtype": "init", "model": "main"}
USAGE = {"type": "result", "modelUsage": {"small": {"outputTokens": 5}, "big": {"outputTokens": 50}, "odd": None}}


@pytest.mark.parametrize("out, want", [
    ([INIT, USAGE], "main"), ([USAGE], "big"), ([{**INIT, "model": 1}, USAGE], "big"), ([{**INIT, "model": "a\nb"}], ""), ([{**INIT, "model": "x" * 101}], ""),
    ([{"type": "assistant", "model": "other"}], ""), ([{"type": "result", "modelUsage": ["x"]}], ""), ([{"type": "result", "modelUsage": {}}], ""),
    ([{"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(INIT)}}], ""),  # 模型写的文字不算
    ([{"response": "好", "status": "SUCCESS"}], ""), ([[1], "x"], ""), ([], "")])
def test_actual_model_is_read_from_the_result(out, want):
    text = "\n".join(json.dumps(o) for o in out)
    assert calls_log.actual(text) == want and calls_log.actual("不是 JSON\n" + text + "\n{坏的") == want


@pytest.mark.parametrize("a, b, want", [("x", "x", True), ("Vendor/X", "x", True), ("a/x", "b/x", True), ("x", "y", False), ("", "", False), (None, None, False),
                                        ("x", None, False), ("x/", "y/", False)])
def test_same_model(a, b, want):
    assert calls_log.same(a, b) is want
