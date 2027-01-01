"""账号额度。只读脱敏样本，CLI 一律替换成项目内的假进程。"""

import json
import sys
import threading
import time
import tomllib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from nexus import db, web
from nexus.auto import quota, scheduler, usage
from nexus.chat import agents
from .test_assignments import BODY, CREATE, flow  # noqa: F401

HERE = Path(__file__).parent
STATE = "/api/auto/state"


def sample(agent):
    return json.loads((HERE / "fixtures" / "quota" / f"{agent}.json").read_text(encoding="utf-8"))["sample"]


@pytest.fixture
def cli(flow, monkeypatch):
    auto, client, calls = flow
    tree = agents.Tree
    modes, commands = {}, []

    def fake(argv, cwd, stdin, chat=True, *env):
        commands.append(argv)
        assert argv[0] in ("codex", "claude", "agy")
        return tree([sys.executable, str(HERE / "fake_usage_cli.py"), modes.get(argv[0], "ok"), *argv], cwd, stdin, chat, *env)

    monkeypatch.setattr(agents, "Tree", fake)
    auto.poller = usage.Poller(auto)
    return auto, client, modes, commands


def run_claude(auto, legacy=False):
    template = tomllib.loads((HERE.parent / "templates" / "auto.toml").read_text(encoding="utf-8"))
    cmd = tuple(template["agents"]["claude"]["implement"])
    assert "stream-json" in cmd and "--verbose" in cmd
    old = tuple("json" if a == "stream-json" else a for a in cmd if a != "--verbose")
    assert not scheduler.command_problem("claude", "implement", old)
    assert scheduler.command_problem("claude", "implement", (*old, "--verbose"))
    assert scheduler.command_problem("claude", "implement", tuple(a for a in cmd if a != "--verbose"))
    auto.settings.commands["claude", "implement"] = old if legacy else cmd
    auto._invoke = scheduler.Auto._invoke.__get__(auto)
    return auto.tick()


@pytest.mark.parametrize("agent", ["codex", "agy", "claude"])
@pytest.mark.parametrize("mode", ["ok", "empty", "fail"])
def test_real_samples_through_cli_and_board(cli, agent, mode):
    auto, client, modes, commands = cli
    modes[agent] = mode
    if agent == "claude":
        client.post(CREATE, json={**BODY, "implementer": "claude", "reviewer": "codex"})
        assert run_claude(auto) == "claude first T-001"
    else:
        auto.poller.refresh(agent)
        assert auto.status()["runs"] == 0
    row = client.get(STATE).json()["usage"][agent]
    assert row["checked"] > 0 and not row.get("stale")
    assert "REDACTED" not in str(row) and "private error" not in str(row)
    assert {a[0] for a in commands} == {agent}
    if mode == "fail":  # 从没成功过：只有原因，没有数字和数据时间
        assert row["error"] and "windows" not in row and "at" not in row
        return
    assert row["at"] == row["checked"] and "error" not in row
    row = usage.read(auto.root, agent)  # 原始快照：样本的重置时间可能已过，看板上会标为已重置（见 test_reset_passed_hides_old_numbers）
    short, week = (row["windows"][k] for k in ("5h", "weekly"))
    if mode == "empty":
        assert (short if agent == "codex" else week)["remaining"] == 0
        if agent != "claude":
            assert row["until"] == db.active_limit_until(auto.db, agent)
        return
    if agent == "codex":
        assert [short["remaining"], week["remaining"]] == [53, 93]
        assert datetime.fromisoformat(short["reset"]).timestamp() == 1797753352
        assert datetime.fromisoformat(week["reset"]).timestamp() == 1798340152
    elif agent == "agy":
        assert short == {"remaining": 100, "reset": "2026-12-20T11:08:03+00:00"}
        assert week["remaining"] == pytest.approx(93.11401248)
        assert row["others"]["Claude and GPT models"]["weekly"]["reset"] is None
    else:
        assert [short["remaining"], week["remaining"]] == [72, 37]
        assert datetime.fromisoformat(week["reset"]).timestamp() == 1797886800


@pytest.mark.parametrize("bad", [None, False, "0", -1, 101, float("nan")])
def test_bad_or_missing_fields_are_not_percentages(bad):
    codex, agy, claude = sample("codex"), sample("agy"), sample("claude")[0]
    limits = codex["result"]["rateLimits"]
    limits["primary"], limits["secondary"] = limits["secondary"], limits["primary"]
    groups = agy["command"]["data"]["groups"]
    groups.reverse()
    groups[0]["buckets"][0]["remaining_fraction"] = 0
    for name, data, item, key in [
        ("codex", codex, limits["secondary"], "usedPercent"),
        ("agy", agy, groups[1]["buckets"][1], "remaining_fraction"),
        ("claude", claude, claude["rate_limit_info"]["unifiedWindows"]["five_hour"], "utilization"),
    ]:
        if bad is None:
            del item[key]
        else:
            item[key] = bad
        result = usage.parse(name, data)
        windows = result["windows"]
        assert windows["5h"]["error"] and "remaining" not in windows["5h"]
        assert windows["weekly"]["remaining"] > 0 and not quota.usage_limit(result, {})
    groups.pop()
    assert "Gemini Models" in usage.parse("agy", agy)["error"]  # response 仍包含完整的文字数据


def test_legacy_json_and_last_stream_event(cli):
    auto, client, modes, commands = cli
    client.post(CREATE, json={**BODY, "implementer": "claude", "reviewer": "codex"})
    run_claude(auto, legacy=True)
    assert "stream-json" not in commands[0]
    assert "stream-json" in usage.read(auto.root, "claude")["error"]
    event = sample("claude")[0]
    usage.claude(auto.root, "\n".join(map(json.dumps, [{"type": "rate_limit_event"}, event, {"type": "result"}])), None)
    saved = usage.read(auto.root, "claude")
    assert saved["windows"]["5h"]["remaining"] == 72
    usage.claude(auto.root, json.dumps({"type": "result", "result": json.dumps(event)}), None)
    assert usage.read(auto.root, "claude") == saved
    usage.claude(auto.root, '{"type":"result"}', None, stream=True)
    assert "rate_limit_event" in usage.read(auto.root, "claude")["error"]


def test_old_agy_skips_usage(cli):
    auto, client, modes, commands = cli
    modes["agy"] = "old"
    auto.poller.refresh("agy")
    assert "需要升级" in client.get(STATE).json()["usage"]["agy"]["error"]
    assert commands == [["agy", "--version"]]


@pytest.mark.parametrize("slow", usage.ACTIVE)
def test_parallel_queries_do_not_block_board(cli, slow, monkeypatch):
    auto, client, modes, commands = cli
    modes[slow] = "slow"
    other = next(a for a in usage.ACTIVE if a != slow)
    monkeypatch.setattr(usage, "TIMEOUT", 2)
    auto.poller.start()
    usage.claude(auto.root, json.dumps(sample("claude")), None)
    deadline = time.monotonic() + 6
    while not usage.read(auto.root, other).get("windows") and time.monotonic() < deadline:
        time.sleep(.02)
    rows = client.get(STATE).json()["usage"]
    assert rows[other]["windows"] and rows["claude"]["windows"] and "at" not in rows[slow]
    while "checked" not in usage.read(auto.root, slow) and time.monotonic() < deadline:
        time.sleep(.02)
    assert "超时" in usage.read(auto.root, slow)["error"] and not auto.poller.calls.trees


def test_shared_cache_sse_age_and_manual_limit(cli, tmp_path):
    auto, client, modes, commands = cli
    other = scheduler.Auto(tmp_path / "other", tmp_path / "other.db", auto.root, interval=None)
    watcher = web.ChangeWatcher(auto.db, auto)
    try:
        db.init_db(other.db)
        modes["codex"] = "empty"
        auto.poller.refresh("codex")
        usage.Poller(other).refresh("codex")
        assert len(commands) == 1 and watcher.changed() and not watcher.changed()
        assert client.get(STATE).json()["usage"] == other.board_status()["usage"]
        assert db.active_limit_until(other.db, "codex") == usage.read(auto.root, "codex")["until"]
        manual = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
        db.set_agent_limit(other.db, "codex", manual, "人工")
        assert db.active_limit_until(auto.db, "codex") == manual
        cache = auto.root / "usage-codex.json"
        cache.write_text(json.dumps({**usage.read(auto.root, "codex"), "at": time.time() - 1801}), encoding="utf-8")
        assert other.board_status()["usage"]["codex"]["stale"]
    finally:
        watcher.close()
        other.close()


@pytest.mark.parametrize("review", [False, True])
def test_exhausted_waits_then_resumes_with_same_agent(cli, review):
    agent = "codex"
    auto, client, modes, commands = cli
    client.post(CREATE, json={**BODY, "implementer": "claude", "reviewer": "codex"} if review else BODY)
    if review:
        assert auto.tick() == "claude first T-001"
    modes[agent] = "empty"
    auto.poller.refresh(agent)
    until = db.active_limit_until(auto.db, agent)
    assert until and auto.tick() is None and not auto.state["paused"]
    modes[agent] = "fail"
    auto.poller.refresh(agent, force=True)
    assert db.active_limit_until(auto.db, agent) == until
    usage._save(auto.root, agent, {"error": "查询失败", "until": (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()})
    assert auto.tick() == ("codex review T-001" if review else "codex first T-001")


def test_mid_call_exhaustion_releases_and_refunds_review(cli):
    auto, client, modes, commands = cli
    client.post(CREATE, json={**BODY, "implementer": "claude", "reviewer": "codex"})
    auto.tick()
    modes["codex"] = "empty"

    def failed(*args):
        db.claim(auto.db, auto.git, "codex", 1)
        return "失败", "任意输出"

    auto._invoke = failed
    assert auto.tick() == "codex review T-001"
    assert auto._tasks()[0]["status"] == "review" and auto.tick() is None
    assert auto.state["rounds"]["T-001"] == 0 and auto.state["quota"]["T-001"] == 1


def test_first_refresh_precedes_dispatch(cli, monkeypatch):
    auto, client, modes, commands = cli
    client.post(CREATE, json=BODY)
    started, resume = threading.Event(), threading.Event()
    query = auto.poller.query

    def pending(agent):
        if agent == "codex":
            started.set()
            resume.wait(5)
        return query(agent)

    monkeypatch.setattr(auto.poller, "query", pending)
    modes["codex"] = "empty"
    auto.poller.start()
    try:
        assert started.wait(3) and auto.tick() is None
        assert auto.status()["runs"] == 0
    finally:
        resume.set()
    deadline = time.monotonic() + 5
    while auto.poller.pending and time.monotonic() < deadline:
        time.sleep(.02)
    assert not auto.poller.pending and db.active_limit_until(auto.db, "codex")
    assert auto.tick() is None and not auto.state["paused"]


def test_later_reset_wins_and_no_rounding_to_zero():
    now = datetime.now(timezone.utc)
    early, late = (int((now + timedelta(hours=h)).timestamp()) for h in (1, 6))
    data = sample("codex")
    slots = data["result"]["rateLimits"]
    slots["primary"].update(usedPercent=100, resetsAt=early)
    slots["secondary"].update(usedPercent=100, resetsAt=late)
    until = quota.usage_limit(usage.parse("codex", data), {})
    assert datetime.fromisoformat(until).timestamp() == late
    slots["secondary"].update(usedPercent=99.99)
    slots["primary"].update(usedPercent=0)
    assert quota.usage_limit(usage.parse("codex", data), {}) is None


def rewrite(auto, agent, **fields):
    path = auto.root / f"usage-{agent}.json"
    path.write_text(json.dumps({**json.loads(path.read_text(encoding="utf-8")), **fields}), encoding="utf-8")


@pytest.mark.parametrize("agent", usage.ACTIVE)
def test_slow_command_under_limit_still_returns_data(cli, agent, monkeypatch):
    """实测 Codex 6–9 秒、agy 两条命令共 18–28 秒，原来每条 12 秒的上限太短。测试按比例缩短：每条命令 1.5 秒、上限 2.5 秒
    （相当于上限 60 秒时单条 36 秒，超过旧的 12 秒）；agy 两条合计超过上限也不算超时，上限是每条命令的。"""
    assert usage.TIMEOUT == 60 and usage.QUERY >= 2 * usage.TIMEOUT
    auto, client, modes, commands = cli
    monkeypatch.setattr(usage, "TIMEOUT", 2.5)
    modes[agent] = "delay"
    auto.poller.refresh(agent)
    row = usage.read(auto.root, agent)
    assert row["windows"]["weekly"]["remaining"] > 0 and "error" not in row


@pytest.mark.parametrize("agent", [*usage.ACTIVE, "claude"])
def test_failure_keeps_last_numbers_and_time(cli, agent, monkeypatch):
    auto, client, modes, commands = cli
    if agent == "claude":
        usage.claude(auto.root, json.dumps(sample("claude")), None)
    else:
        auto.poller.refresh(agent)
    good = usage.read(auto.root, agent)
    assert good["windows"] and not db.active_limit_until(auto.db, agent)
    rewrite(auto, agent, at=good["at"] - 60)
    if agent == "claude":
        usage.claude(auto.root, '{"type":"result"}', "失败", stream=True)  # 自动任务失败，没带回额度事件
        reason = "未收到额度事件"
    else:
        monkeypatch.setattr(usage, "TIMEOUT", 1)
        modes[agent] = "slow"
        auto.poller.refresh(agent, force=True)
        reason = "查询超时"
    row, shown = usage.read(auto.root, agent), client.get(STATE).json()["usage"][agent]
    assert row["windows"] == good["windows"] and row.get("others") == good.get("others")
    assert row["at"] == good["at"] - 60 < row["checked"] and reason in row["error"]
    assert shown["at"] == row["at"] and shown["error"] == row["error"] and shown["windows"] and not shown["stale"]
    assert not row.get("until") and not db.active_limit_until(auto.db, agent)  # 旧数字不产生限流
    rewrite(auto, agent, at=time.time() - 1801)
    assert client.get(STATE).json()["usage"][agent]["stale"]


def test_retained_numbers_do_not_extend_limit(cli):
    auto, client, modes, commands = cli
    modes["codex"] = "empty"
    auto.poller.refresh("codex")
    until = usage.read(auto.root, "codex")["until"]
    modes["codex"] = "fail"
    rewrite(auto, "codex", checked=1)
    auto.poller.refresh("codex")
    row = usage.read(auto.root, "codex")
    assert row["windows"]["5h"]["remaining"] == 0 and row["error"] and row["until"] == until
    assert db.active_limit_until(auto.db, "codex") == until


def test_reset_passed_hides_old_numbers(cli):
    auto, client, modes, commands = cli
    auto.poller.refresh("agy")
    now = datetime.now(timezone.utc)
    past, later = ((now + timedelta(hours=h)).isoformat() for h in (-1, 1))
    group = {"5h": {"remaining": 30, "reset": past}, "weekly": {"remaining": 60, "reset": None}}
    rewrite(auto, "agy", windows={"5h": {"remaining": 20, "reset": past}, "weekly": {"remaining": 50, "reset": later}},
            others={"Claude and GPT models": group})
    row = client.get(STATE).json()["usage"]["agy"]
    assert row["windows"] == {"5h": {"reset": past, "expired": True}, "weekly": {"remaining": 50, "reset": later}}
    assert row["others"]["Claude and GPT models"] == {**group, "5h": {"reset": past, "expired": True}}
    assert usage.read(auto.root, "agy")["windows"]["5h"]["remaining"] == 20  # 只影响显示，快照文件不变


def test_failed_queries_keep_interval(cli):
    auto, client, modes, commands = cli
    queries = lambda: commands.count(["agy", "usage", "--json"])  # noqa: E731
    modes["agy"] = "empty"  # 零额度且没有重置时间：成功时提前复查
    auto.poller.refresh("agy")
    early = time.time() - (usage.INTERVAL - usage.QUERY) - 1
    rewrite(auto, "agy", checked=early)
    modes["agy"] = "fail"  # 假 CLI 的 fail 对所有命令都失败，版本已缓存，只执行 usage
    auto.poller.refresh("agy")
    assert queries() == 2 and usage.read(auto.root, "agy")["error"]
    for _ in range(3):  # 循环每 15 秒检查一次：失败后不提前复查，也不连续重试
        auto.poller.refresh("agy")
    rewrite(auto, "agy", checked=early)
    auto.poller.refresh("agy")
    assert queries() == 2
    rewrite(auto, "agy", checked=time.time() - usage.INTERVAL - 1)
    auto.poller.refresh("agy")
    assert queries() == 3 and len(commands) == 4


def test_agy_version_once_per_run(cli, monkeypatch):
    auto, client, modes, commands = cli
    for _ in range(3):
        auto.poller.refresh("agy", force=True)
    assert commands.count(["agy", "--version"]) == 1 and commands.count(["agy", "usage", "--json"]) == 3
    monkeypatch.setattr(usage, "_stamp", lambda exe: (exe, "升级后"))
    auto.poller.refresh("agy", force=True)
    assert commands.count(["agy", "--version"]) == 2


@pytest.mark.parametrize("mode", ["fail", "slow"])
def test_agy_version_failure_checked_once_per_run(cli, mode, monkeypatch):
    """评审第 1 轮：首次 --version 就失败（退出码非零或超时）也按程序文件标记记下，连续失败期间同一程序只执行一次。"""
    auto, client, modes, commands = cli
    monkeypatch.setattr(usage, "TIMEOUT", 1)
    modes["agy"] = mode
    for _ in range(3):
        auto.poller.refresh("agy")
        row = usage.read(auto.root, "agy")
        assert ("超时" if mode == "slow" else "退出码") in row["error"] and "windows" not in row
        rewrite(auto, "agy", checked=time.time() - usage.INTERVAL - 1)  # 满 5 分钟的普通轮询
    assert commands == [["agy", "--version"]]
    monkeypatch.setattr(usage, "_stamp", lambda exe: (exe, "升级后"))
    modes["agy"] = "ok"
    auto.poller.refresh("agy")
    assert commands[1:] == [["agy", "--version"], ["agy", "usage", "--json"]]
    assert "error" not in usage.read(auto.root, "agy")


def test_old_cache_format_still_readable(cli):
    auto, client, modes, commands = cli
    at = time.time() - 10
    windows = {k: {"remaining": 40, "reset": None} for k in usage.WINDOWS}
    (auto.root / "usage-codex.json").write_text(json.dumps({"windows": windows, "until": None, "at": at}), encoding="utf-8")
    (auto.root / "usage-agy.json").write_text(json.dumps({"error": "查询超时", "until": None, "at": at}), encoding="utf-8")
    rows = client.get(STATE).json()["usage"]
    assert rows["codex"]["windows"] == windows and rows["codex"]["at"] == rows["codex"]["checked"] == at
    assert rows["agy"]["error"] == "查询超时" and rows["agy"]["checked"] == at and "at" not in rows["agy"]
    for agent in usage.ACTIVE:  # 旧记录的时间按查询时间算间隔
        auto.poller.refresh(agent)
    assert commands == []


def test_close_ends_slow_query_immediately(cli):
    auto, client, modes, commands = cli
    modes["codex"] = "slow"
    worker = threading.Thread(target=auto.poller.refresh, args=("codex",), daemon=True)
    worker.start()
    deadline = time.monotonic() + 5
    while not auto.poller.calls.trees and time.monotonic() < deadline:
        time.sleep(.02)
    assert client.get(STATE).status_code == 200 and auto.poller.calls.trees
    began = time.monotonic()
    auto.poller.close()
    worker.join(5)
    assert not worker.is_alive() and time.monotonic() - began < 4
    assert not auto.poller.calls.trees and "checked" not in usage.read(auto.root, "codex")


def test_invalid_account_cache_does_not_break_state(cli):
    auto, client, modes, commands = cli
    auto.poller.refresh("agy")
    (auto.root / "usage-codex.json").write_text('{"error":"x","at":1,"until":NaN}', encoding="utf-8")
    data = client.get(STATE).json()["usage"]
    assert "异常" in data["codex"]["error"] and data["agy"]["windows"]
