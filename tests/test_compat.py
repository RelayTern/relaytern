"""接入兼容接口的其他模型（T-143，nexus/compat.py）：接口地址的核对，两家的参数和环境变量，按单价算费用。实际的模型名在 test_models.py。

命令行工具是假的（test_api_launch.py 的 pc，tests/fake_api_cli.py），真实地启动进程。"""

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from nexus import api, calls as calls_log, compat, spend
from nexus import db as nx
from nexus.chat import agents
from tests.test_api import CLAUDE, CODEX, OTHER, PRICES, SECRET, app, cipher, error, make as add, owner, saved  # noqa: F401  fixture
from tests.test_api_launch import EXTRA, POLICY, attempt, claude_says, codex_says, lines, local, pc, runs  # noqa: F401  fixture

URL, HERE = "https://models.example.invalid/v1", "http://127.0.0.1:11434"
MODEL = "Vendor/coder-7b"
MINE = {"base_url": URL, "model": MODEL, "prices": PRICES, "confirmed": True}
TO_CLAUDE, TO_CODEX = {**CLAUDE, **MINE}, {**CODEX, **MINE}
USED = {"input_tokens": 600, "cache_read_input_tokens": 400, "output_tokens": 10}  # Claude Code 的写法：输入不含缓存
USD = (600 * 1.25 + 400 * 0.125 + 10 * 10) / 1_000_000


# ---------- 验收标准 2：接口地址 ----------


@pytest.mark.parametrize("url", ["https://a.example", "https://a.example/", " https://A.example:8443/v1/x_y-z ", "http://127.0.0.1:11434", "http://localhost/v1", "http://LOCALHOST:1"])
def test_good_addresses(url):
    assert compat.problem(compat.clean(url)) == "" and not compat.clean(url).endswith("/")


BAD = ["http://a.example", "http://10.0.0.2:8000", "http://127.0.0.1.a.example", "http://localhost.a.example", "http://127.0.0.2", "http://0.0.0.0", "http://[::1]:80",
       "https://user:" + "pass-in-url" + "@a.example", "https://user@a.example",  # 拼出来：不能让公开导出的密钥扫描当成真的
       "http://127.0.0.1@a.example", "http://localhost:80" + "@a.example", "https://a.example/?k=pass-in-url", "https://a.example?x",
       "https://a.example/#x", "https://a.example/a b", "https://a.example/%41", "https://a.example/&calc", "https://a.example/\"x", "https://a.example/$x", "https://a.example\\x",
       "https://例子.example", "https://a.example/\nx", "https://", "https:///x", "https://-a.example", "https://a.example:0", "https://a.example:65536", "https://a.example:x",
       "a.example", "ftp://a.example", "file:///c:/x", "HTTPS://a.example", "//a.example", "/", "https://a.example/" + "x" * 200, 5, True, ["https://a.example"], {"a": 1}]


@pytest.mark.parametrize("url", BAD, ids=repr)
def test_bad_addresses_are_refused_and_not_repeated(owner, cipher, dbp, url):  # noqa: F811
    for body in (TO_CLAUDE, TO_CODEX):
        text = error(owner.post("/api/connections", json={**body, "base_url": url}))
        assert "接口地址：" in text and "pass-in-url" not in text, text
    assert saved(owner) == []


def test_address_needs_model_prices_and_a_confirmation(owner, cipher):  # noqa: F811
    for body in (TO_CLAUDE, TO_CODEX):
        post = lambda **change: error(owner.post("/api/connections", json={**body, **change}))  # noqa: B023, E731
        assert "模型名：填了接口地址就要填" in post(model="") and "模型名：填了接口地址就要填" in post(model=None)
        assert all(f"{label}：要填大于 0" in post(prices=None) for label in api.PRICES.values())
        assert "缓存输入单价：要填大于 0" in (text := post(prices={**PRICES, "cached": 0})) and "输出单价" not in text
        for no in (False, None, "true", 1):
            assert "要先勾选确认才能保存" in post(confirmed=no)
        assert "API 密钥：要填" in post(key="")  # 外部地址一定要密钥
        assert "里面不能有 API 密钥" in post(base_url=f"https://a.example/{body['key']}")
    assert saved(owner) == []
    for none in ("", None, "  "):  # 没填就是官方，不用确认
        made = owner.post("/api/connections", json={**CLAUDE, "name": f"官方{none!r}", "base_url": none})
        assert made.status_code == 200 and made.json()["connections"][-1]["base_url"] == ""


def test_address_is_shown_and_cannot_be_changed(owner, cipher):  # noqa: F811
    made = add(owner, TO_CLAUDE)
    [one] = saved(owner)
    assert (one["base_url"], one["model"], one["prices"], one["last4"], one["problem"]) == (URL, MODEL, PRICES, OTHER[-4:], "")
    edit = {"name": "新名字", "model": "other", "daily_usd": 3, "prices": PRICES}
    for url in (HERE, "", None, "https://other.example"):
        assert "接口地址：添加以后不能改" in error(owner.post(f"/api/connections/{made}/edit", json={**edit, "base_url": url}))
    assert "模型名：填了接口地址就要填" in error(owner.post(f"/api/connections/{made}/edit", json={**edit, "model": ""}))
    assert owner.post(f"/api/connections/{made}/edit", json=edit).json()["connections"][0] | {"created": ""} == {
        **one, "name": "新名字", "model": "other", "daily_usd": 3, "created": ""}


def test_local_address_may_have_no_key(owner, cipher):  # noqa: F811
    made = add(owner, {**TO_CODEX, "base_url": HERE, "key": ""})
    [one] = saved(owner)
    assert (one["last4"], one["problem"]) == ("", "")
    assert owner.post(f"/api/connections/{made}/key", json={"key": SECRET}).json()["connections"][0]["last4"] == SECRET[-4:]
    assert owner.post(f"/api/connections/{made}/key", json={"key": ""}).json()["connections"][0]["last4"] == ""
    assert "API 密钥：要填" in error(owner.post("/api/connections", json={**TO_CODEX, "name": "短的", "base_url": HERE, "key": "short"}))


def test_file_made_before_addresses_still_works(owner, nexus_data, cipher):  # noqa: F811
    """T-142 的 api.db 没有 base_url 这一列：能读，当作官方；下一次改动时补上。"""
    path = nexus_data / "api" / "api.db"
    path.parent.mkdir(parents=True)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute(api.SCHEMA)
        conn.execute("INSERT INTO connections(name, cli, model, daily_usd, input, cached, output, secret, last4, created) VALUES ('旧的', 'codex', 'm', 5, 1, 1, 1, ?, 'WXYZ', 'x')",
                     (api.encrypt(SECRET),))
    before = path.read_bytes()
    [one] = saved(owner)
    assert (one["name"], one["base_url"], one["problem"]) == ("旧的", "", "") and path.read_bytes() == before
    assert owner.post("/api/connections/use", json={"cli": "codex", "connection": one["id"]}).json()["problem"] == ""
    add(owner, TO_CLAUDE)
    assert [c["base_url"] for c in saved(owner)] == ["", URL]


# ---------- 验收标准 1：参数和环境变量，密钥不在参数里 ----------


def extra(call) -> dict:
    return {k: call.env[k] for k in EXTRA & call.env.keys()}


@pytest.mark.parametrize("url, key, token, proxy", [(URL, OTHER, OTHER, None), (HERE, OTHER, OTHER, "127.0.0.1,localhost"), (HERE, "", "nexus-no-key", "127.0.0.1,localhost")],
                         ids=["remote", "local", "local-no-key"])
def test_claude_gets_address_token_and_models(pc, url, key, token, proxy):  # noqa: F811
    r = attempt(pc, {**TO_CLAUDE, "base_url": url, "key": key})
    assert r["ok"] and r["cost_usd"] == pytest.approx((10 * 1.25 + 5 * 0.125 + 3 * 10) / 1e6) == r["usage"]["cost_usd"]  # 不用它报告的 0.0123
    version, run = pc.calls("claude")
    assert not extra(version)
    assert extra(run) == {"ANTHROPIC_BASE_URL": url, "ANTHROPIC_AUTH_TOKEN": token, "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1", **dict.fromkeys(compat.MODELS, MODEL)}
    assert {"ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_SMALL_FAST_MODEL"} <= set(compat.MODELS)
    assert run.args[run.args.index("--model") + 1] == MODEL and run.args.count("--model") == 1 and "--max-budget-usd" not in run.args
    assert run.env.get("NO_PROXY") == proxy
    assert token not in str(run.args) + run.stdin + str(version) and not [a for a in run.args if "claude-" in a]


@pytest.mark.parametrize("url, key, proxy", [(URL, SECRET, None), (HERE, SECRET, "old.example,127.0.0.1,localhost"), (HERE, "", "old.example,127.0.0.1,localhost")],
                         ids=["remote", "local", "local-no-key"])
def test_codex_gets_a_provider_for_this_start_only(pc, monkeypatch, url, key, proxy):  # noqa: F811
    if proxy:
        monkeypatch.setenv("NO_PROXY", "old.example")
    r = attempt(pc, {**TO_CODEX, "base_url": url, "key": key})
    assert r["ok"] and r["cost_usd"] == pytest.approx(USD)
    *checks, probe, run = pc.calls("codex")
    provider = [f"model_providers.nexus.{x}" for x in ("name=nexus", f"base_url={url}", "wire_api=responses", "requires_openai_auth=false")]
    want = ["model_provider=nexus", *provider, *(["model_providers.nexus.env_key=NEXUS_COMPAT_KEY"] if key else []), POLICY + "false"]
    end = run.args.index("-") + 1
    assert run.args[end:] == [a for pair in want for a in ("-c", pair)]
    assert run.args[run.args.index("--model") + 1] == MODEL and run.args.count("--model") == 1
    assert {k: v for k, v in extra(run).items() if k != "CODEX_HOME"} == ({"NEXUS_COMPAT_KEY": key} if key else {})
    assert run.env.get("NO_PROXY") == proxy
    assert local(probe) and probe.env["NEXUS_COMPAT_KEY"].startswith("nexus-") and "CODEX_API_KEY" not in probe.env  # 核对用随机的假密钥，请求只到本机
    assert "model_providers.nexus.env_key=NEXUS_COMPAT_KEY" in probe.args and url not in str(probe.args)
    assert SECRET not in str(run.args) + run.stdin + str(checks) + str(probe)


@pytest.mark.parametrize("auth", [None, "Bearer other", False], ids=["none", "other", "no-request"])
def test_codex_that_ignores_the_key_variable_is_not_started(pc, auth):  # noqa: F811
    pc.plan["codex"]["auth"] = auth
    assert "不能确认这个版本的 Codex（0.180.0）支持 NEXUS_COMPAT_KEY" in attempt(pc, TO_CODEX, 400)["error"] and not runs(pc, "codex")


def test_settings_that_change_the_models_stop_it(pc):  # noqa: F811
    """设置文件的 env 会盖过 Nexus 传的：接口地址、后台任务的模型都不能被改掉。官方接入照旧不管模型。"""
    (pc.user / ".claude").mkdir()
    path = pc.user / ".claude" / "settings.json"
    for name in ("ANTHROPIC_BASE_URL", *compat.MODELS):
        path.write_text(json.dumps({"env": {name: "value-that-must-not-show"}}), encoding="utf-8")
        with pytest.raises(nx.NexusError, match=f"env 里写了 {name}，") as e:
            compat.settings((), URL)
        assert "must-not-show" not in str(e.value)
    compat.settings((), "")  # 最后一个只改模型，官方接入不拦
    assert "没有启动" in attempt(pc, TO_CLAUDE, 400)["error"] and not runs(pc, "claude")
    assert attempt(pc, CLAUDE | {"name": "官方"})["ok"]


@pytest.mark.parametrize("body, says, reason", [
    (TO_CLAUDE, claude_says("API Error: Connection refused", True), "接口地址不对"),
    (TO_CODEX, lines({"type": "error", "message": "unexpected status 404 Not Found"}), "接口地址不对"),
    (TO_CODEX, lines({"type": "error", "message": "status 401 Unauthorized"}), "密钥错误"),
    ({**CODEX}, lines({"type": "error", "message": "unexpected status 404 Not Found"}), "没有成功，原因见下面的原文"),  # 官方的不变
], ids=["refused", "404", "401", "official"])
def test_failures_mention_the_address(pc, body, says, reason):  # noqa: F811
    pc.plan[body["cli"]]["run"] = [1, says, ""]
    r = attempt(pc, body)
    assert not r["ok"] and r["reason"].startswith(reason), r


def test_the_key_is_removed_from_the_output(pc, nexus_data, dbp):  # noqa: F811
    for body, says in ((TO_CLAUDE, claude_says), (TO_CODEX, codex_says)):
        pc.plan[body["cli"]]["run"] = [0, says("答 {KEY} 完"), "err {KEY}"]
        assert attempt(pc, body)["text"] == f"答 {agents.HIDDEN} 完"  # attempt 已经查过回应里没有密钥
    assert not [p for folder in (nexus_data, dbp.parent) for p in folder.rglob("*") if p.is_file() and any(k.encode() in p.read_bytes() for k in (SECRET, OTHER))]


# ---------- 验收标准 3：用户自己的配置文件 ----------


def test_user_configuration_is_untouched(pc):  # noqa: F811
    texts = {".codex/config.toml": 'model = "mine"\n', ".codex/auth.json": "{}", ".claude/settings.json": '{"env": {"FOO": "1"}}', ".claude/.credentials.json": "{}", ".claude.json": "{}"}
    for name, text in texts.items():
        (pc.user / name).parent.mkdir(exist_ok=True)
        (pc.user / name).write_text(text, encoding="utf-8")
    look = lambda: {p.relative_to(pc.user).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns) for p in pc.user.rglob("*") if p.is_file()}  # noqa: E731
    before = look()
    assert set(before) == set(texts)
    assert attempt(pc, TO_CLAUDE)["ok"] and attempt(pc, TO_CODEX)["ok"]
    assert look() == before
    for call in pc.calls("codex"):  # Codex 每次都用新建的配置目录，不是用户的
        assert pc.user not in Path(call.env["CODEX_HOME"]).parents and call.codex_home == []


# ---------- 验收标准 5：官方接入和 T4 一样 ----------


def test_official_connections_are_unchanged(pc):  # noqa: F811
    assert attempt(pc, CLAUDE)["cost_usd"] == 0.0123 and attempt(pc, CODEX)["ok"]  # 费用仍用 Claude Code 报告的
    [mine], [theirs] = runs(pc, "claude"), runs(pc, "codex")
    assert extra(mine) == {"ANTHROPIC_API_KEY": OTHER, "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1"} and mine.args[-2:] == ["--max-budget-usd", "2.5000"]
    assert {k: v for k, v in extra(theirs).items() if k != "CODEX_HOME"} == {"CODEX_API_KEY": SECRET} and theirs.args[-3:] == ["-", "-c", POLICY + "false"]
    [probe] = filter(local, pc.calls("codex"))
    assert "model_providers.nexus.requires_openai_auth=true" in probe.args and not [a for a in probe.args if "env_key" in a or "wire_api" in a]
    assert "NO_PROXY" not in mine.env and "NO_PROXY" not in theirs.env


# ---------- 费用：一律按单价算 ----------


def result(**more) -> dict:
    return {"type": "result", "total_cost_usd": 99, **more}


SUB = {"inputTokens": 600, "cacheReadInputTokens": 400, "outputTokens": 10}


@pytest.mark.parametrize("cli, events, want", [
    ("claude", [result(usage=USED)], USD),
    ("claude", [result(usage=USED, modelUsage={"a": SUB, "b": SUB})], 2 * USD),  # modelUsage 包含子任务
    # 和拆分四项用量之前一样：按包含读写缓存的总量选最大的一份，相同时取最后一份，写缓存按输入价。
    ("claude", [result(modelUsage={"a": {**SUB, "inputTokens": 300, "cacheCreationInputTokens": 300}}),
                result(usage={**USED, "input_tokens": 100, "cache_read_input_tokens": 900})], (100 * 1.25 + 900 * 0.125 + 100) / 1e6),
    ("claude", [result(modelUsage={"a": {**SUB, "cacheCreationInputTokens": 100}, "b": SUB}), result(usage=USED)], 2 * USD + 100 * 1.25 / 1e6),
    ("claude", [result(usage=USED), result(usage={**USED, "input_tokens": 700})], (700 * 1.25 + 400 * 0.125 + 100) / 1e6),  # 几个结果是累计的，不相加
    ("claude", [result(usage={**USED, "cache_creation_input_tokens": 100})], USD + 100 * 1.25 / 1e6),  # 写缓存按输入价
    ("claude", [result(is_error=True, usage=USED)], USD),
    ("claude", [result(usage=USED, modelUsage={"a": {"inputTokens": "x"}})], USD),
    ("claude", [result()], None), ("claude", [result(usage={"input_tokens": 5})], None), ("claude", [result(usage={"input_tokens": -1, "output_tokens": 1})], None),
    ("claude", [result(usage={"input_tokens": 0, "output_tokens": 0})], None),  # 服务方不报告时工具写 0：不当作没花钱
    ("claude", [{"type": "assistant", "usage": USED}], None), ("claude", [], None),
    ("codex", [{"type": "turn.completed", "usage": {"input_tokens": 1000, "cached_input_tokens": 400, "output_tokens": 10}}], USD),
    ("codex", [{"type": "turn.completed", "usage": {"input_tokens": 0, "output_tokens": 0}}], None), ("codex", [], None),
])
def test_cost_uses_the_entered_prices(cli, events, want):
    got = spend.cost({"cli": cli, "base_url": URL, **PRICES}, "\n".join(map(json.dumps, events)))
    assert got == (want if want is None else pytest.approx(want))


def test_code_budget():
    """CONFIRMED.md「安装和首次使用向导」（2026-12-29）：compat.py、calls.py 分别不超过 150、65 行。"""
    for module, most in ((compat, 150), (calls_log, 65)):
        assert len(Path(module.__file__).read_text(encoding="utf-8").splitlines()) <= most
