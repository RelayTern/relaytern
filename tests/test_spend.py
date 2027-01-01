"""改用 API 接入（T-142，nexus/spend.py）：自动流转和群聊用会员登录还是某个接入、每天花了多少、到了上限怎么办。

沿用 test_auto.py 的假 CLI；api.launch（核对命令行工具，见 test_api_launch.py）换成只给环境变量的：测试绝不会启动真实的 CLI。
费用由假 CLI 报告（FAKE_AUTO_USAGE_<名字>）。「今天」固定是 DAY（T-149）：用真的日期时，测试跑到一半过了午夜，前后记的就不是同一天。
「第二天」把 spend.date 换成 DAY 的后一天。"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import threading
import tomllib
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from nexus import api, calls as calls_log, db as nx, mcp_server, spend
from nexus.auto import globals as shared, notify, quota, scheduler, starter
from nexus.chat import agents, config
from nexus.chat.runner import Runner
from nexus.chat.store import SYSTEM, Store
from nexus.db import NexusError

from .conftest import together
from .test_api import CLAUDE, CODEX, OTHER, SECRET, app, cipher, error, owner  # noqa: F401  fixture
from .test_auto import ROOT, WAIT, calls, draft_command, fake_clis, make, project, review_args, status, to_review, wait_until  # noqa: F401  fixture
from .test_auto_globals import in_background, make as projects, review, tick  # noqa: F401  fixture
from .test_auto_parallel import switch
from .test_auto_start import first_md, new  # noqa: F401  fixture
from .test_chat import FAKE as FAKE_CHAT, ai, fake_data, settle
from .test_keys import events
from .test_notify import fake_gh, notifier, notify_toml, opened  # noqa: F401  fixture

REAL_TREE = agents.Tree
USAGE = {"input_tokens": 1000, "cached_input_tokens": 400, "output_tokens": 10}
USD = (600 * 1.25 + 400 * 0.125 + 10 * 10) / 1_000_000  # 上面的用量按 CODEX 的单价
KEYS = {"claude": "ANTHROPIC_API_KEY", "codex": "CODEX_API_KEY"}
POLICY = ("-c", api.POLICY + "false")
DAY, DATED = date(2026, 3, 31), (spend, shared, scheduler, notify)  # 测试里的今天；nexus 里会看今天是几号的模块，都换成它


def fix_today(monkeypatch) -> None:
    for module in DATED:
        monkeypatch.setattr(module, "date", SimpleNamespace(today=lambda: DAY))


@pytest.fixture(autouse=True)
def fixed(monkeypatch) -> None:
    """这个文件里的用例都用固定的日期，不用 pay 的也一样。"""
    fix_today(monkeypatch)


@pytest.fixture
def pay(nexus_data, monkeypatch, cipher):  # noqa: F811
    """两个接入都建好，还没有选。use(哪一家) 改用它的接入，use(哪一家, False) 改回会员登录；launched 是每次启动前拿到的（哪一家，密钥）。"""
    fix_today(monkeypatch)  # test_models.py 也用 pay，那里没有上面的 fixed
    launched, said = [], []

    def launch(cli, key, cwd, home, project, install, url="", model=""):  # noqa: ARG001
        launched.append((cli, key))
        home.mkdir(parents=True)
        return {KEYS[cli]: key, **({"CODEX_HOME": str(home)} if cli == "codex" else {})}, POLICY if cli == "codex" else ()

    monkeypatch.setattr(api, "launch", launch)
    monkeypatch.setenv("FAKE_AUTO_USAGE_CODEX", json.dumps(USAGE))
    monkeypatch.setenv("FAKE_AUTO_USAGE_CLAUDE", "0.25")
    store = api.Store(nexus_data, lambda action, detail: said.append((action, detail)))
    ids = {body["cli"]: store.add(body)["connections"][-1]["id"] for body in (CODEX, CLAUDE)}

    def use(cli: str, on: bool = True) -> dict:
        return store.use({"cli": cli, "connection": ids[cli] if on else None})

    def spent(cli: str, usd: float, day: str = "", state: str = "done", until: float = 0) -> None:  # 记一次已经花掉的
        with spend._open(nexus_data, write=True) as conn:
            conn.execute("INSERT INTO calls(connection, day, project, what, room, until, state, usd) VALUES (?, ?, 'x', 'x', ?, ?, ?, ?)",
                         (ids[cli], day or DAY.isoformat(), usd, until, state, usd if state == "done" else None))

    def sql(command: str, *args) -> None:  # 直接改 api.db，模拟内容不全
        with closing(sqlite3.connect(store.path)) as conn, conn:
            conn.execute(command, args)

    return SimpleNamespace(root=nexus_data, store=store, ids=ids, use=use, spent=spent, sql=sql, launched=launched, said=said,
                           state=lambda cli="codex": spend.state(nexus_data, cli))


def rows(root: Path) -> list[dict]:
    with spend._open(root) as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM calls ORDER BY id")] if conn else []


def tomorrow(monkeypatch, days: int = 1) -> None:
    monkeypatch.setattr(spend, "date", SimpleNamespace(today=lambda: DAY + timedelta(days)))


def later(**delta) -> str:
    return (datetime.now(timezone.utc) + timedelta(**delta)).isoformat(timespec="seconds")


@pytest.fixture
def chat_cwd(tmp_path):
    cwd = tmp_path / "work"
    (cwd / ".codex").mkdir(parents=True)
    (cwd / ".codex" / "config.toml").write_text('[mcp_servers.nexus]\ncommand = "fake-nexus"\n', encoding="utf-8")
    return cwd


def chat(pay, cwd: Path, folder: Path, kind: str = "project") -> Runner:
    """和 routes.Chat 一样建一个群：(cwd, ROOT) 是看板的项目和 Nexus 安装目录。"""
    return Runner(config.parse(fake_data(), kind), Store(folder / "chat" / "x.jsonl"), cwd, (cwd, ROOT), data=pay.root)


def waits(auto, tmp_path, count: int = 0) -> None:
    """没有启动：不算失败、不占轮数和次数，也不暂停。"""
    before = auto.status()
    assert auto.tick() is None and len(calls(tmp_path)) == count
    after = auto.status()
    assert after["enabled"] and not after["halt"] and after["runs"] == before["runs"]
    assert {t: (v["rounds"], v["paused"]) for t, v in after["tasks"].items()} == {t: (v["rounds"], "") for t, v in before["tasks"].items()}


def test_no_test_here_looks_at_the_real_date():
    """固定日期的依据（T-149）：nexus 里没有别的模块读今天的日期，这个文件里也不读。以后加了新的，在这里就会失败，要一起写进 DATED。"""
    reads = re.compile(r"\bdate\.today\(|\.date\(\)|datetime\.today\(")
    found = {p for p in (ROOT / "nexus").rglob("*.py") if reads.search(p.read_text(encoding="utf-8"))}
    assert found == {Path(m.__file__) for m in DATED} and all(m.date.today() == DAY for m in DATED)
    assert len(reads.findall(Path(__file__).read_text(encoding="utf-8"))) == 1  # 只有上面这一行


# ---------- 验收标准 1：默认情况下和以前完全一样 ----------


@pytest.mark.parametrize("back", [False, True], ids=["never-chosen", "changed-back"])
def test_member_login_is_unchanged(pay, make, project, dbp, tmp_path, monkeypatch, back):  # noqa: F811
    if back:
        for cli in pay.ids:
            pay.use(cli)
            pay.use(cli, False)
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    auto = make()
    to_review(dbp, project)
    assert auto.tick() == "codex review T-001" and auto.tick() == "claude implement T-001"
    codex, claude = calls(tmp_path)
    assert codex["args"] == draft_command("codex", "review")[1:]
    assert [a for a in claude["args"] if "budget" in a] == [] and claude["args"][:2] == draft_command("claude", "implement")[1:3]
    for c in (codex, claude):
        assert not {*KEYS.values(), "NEXUS_API", "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"} & set(c["env"])  # CODEX_HOME 本来就照看板的环境传
    assert pay.launched == [] and not (pay.root / "api" / "spend.db").exists() and not list((pay.root / "api").glob("run-*"))
    st = auto.board_status()
    assert st["api"] == {a: {"api": False, "problem": ""} for a in ("claude", "codex")}
    assert st["tasks"]["T-001"]["calls"] == {"1-codex.log": ["会员登录 · 默认模型"], "2-claude.log": ["会员登录 · 默认模型"]}
    assert not st["same_model"] and not st["tasks"]["T-001"]["same_model"]
    assert "会员登录" not in auto.read_log("T-001", "1-codex.log")  # 日志的写法也不变


def test_member_call_passes_the_same_arguments_to_invoke(nexus_data, monkeypatch):
    seen = []
    monkeypatch.setattr(agents, "invoke", lambda *args, **kw: seen.append((args, kw)) or agents.Result("好", {"output_tokens": 1}, 5))
    member, begin = config.parse(fake_data(), "general").members["claude"], lambda make: make()
    for root in (nexus_data, None):
        res = spend.chat(root, member, "你好", ROOT, begin, (ROOT, ROOT, ROOT), ())
        assert (res.text, res.usage, res.duration_ms, res.model) == ("好", {"output_tokens": 1}, 5, calls_log.model_of(member.command))
    assert seen == [((member, "你好", ROOT, begin, (ROOT, ROOT, ROOT), ()), {})] * 2


# ---------- 验收标准 2：切换以后都用接入 ----------


def check(call: dict, cli: str) -> None:
    """一次用接入的调用：模型名、环境变量、Claude 的 --max-budget-usd。"""
    args, env = call["args"], set(call["env"])
    assert KEYS[cli] in env and "NEXUS_API" in env and SECRET not in str(call) and OTHER not in str(call)
    if cli == "codex":
        assert args[args.index("--model") + 1] == CODEX["model"] and args.count("--model") == 1 and tuple(args[-2:]) == POLICY and "CODEX_HOME" in env
        assert KEYS["claude"] not in env and "--max-budget-usd" not in args
    else:
        assert args[-2] == "--max-budget-usd" and KEYS["codex"] not in env


def test_review_rework_and_first_implementation_use_the_connection(pay, first_md, make, project, dbp, tmp_path, monkeypatch):  # noqa: F811
    pay.use("codex"), pay.use("claude")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    auto = make()
    tid = new(auto, "claude")
    assert [auto.tick() for _ in range(3)] == ["claude first T-001", "codex review T-001", "claude implement T-001"]
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    assert auto.tick() == "codex review T-001" and status(dbp, tid) == "approve"
    made = calls(tmp_path)
    for call in made:
        check(call, call["name"])
    assert [c["args"][-1] for c in made if c["name"] == "claude"] == ["2.5000", "2.2500"]  # 今天剩下的额度
    assert pay.launched == [("claude", OTHER), ("codex", SECRET)] * 2
    codex, claude = pay.state("codex"), pay.state("claude")
    assert (codex["today"], claude["today"]) == (pytest.approx(2 * USD), 0.5) and codex["unknown"] == claude["running"] == 0
    assert [(r["what"], r["state"], r["project"]) for r in rows(pay.root)] == [
        (f"T-001 {what}", "done", str(project.resolve())) for what in ("第一次实现", "评审", "返工", "评审")]
    kept = auto.board_status()
    mine, theirs = "「Anthropic」· 约 $0.2500 · 默认模型", f"「我的 OpenAI」· 约 ${USD:.4f} · 模型 {CODEX['model']}"  # 接入里没填模型名的用原来配置的
    assert kept["tasks"]["T-001"]["calls"] == {"1-claude.log": [mine], "1-codex.log": [theirs], "2-claude.log": [mine], "2-codex.log": [theirs]}
    assert kept["api"]["codex"] | {"today": 0, "left": 0} == {"api": True, "problem": "", "connection": pay.ids["codex"], "name": "我的 OpenAI", "model": CODEX["model"], "limit": 5,
                                                              "today": 0, "left": 0, "unknown": 0, "freed": 0, "running": 0, "full": False, "until": None}
    assert "（「我的 OpenAI」· 约 $" in auto.read_log("T-001", "1-codex.log")
    assert not list((pay.root / "api").glob("run-*"))  # 新建的 CODEX_HOME 用完就删
    assert not [p for p in pay.root.rglob("*") if p.is_file() and (SECRET.encode() in p.read_bytes() or OTHER.encode() in p.read_bytes())]


@pytest.mark.parametrize("kind", ["project", "general"])
def test_both_kinds_of_chat_use_the_connection(pay, chat_cwd, tmp_path, monkeypatch, kind):
    started = []
    monkeypatch.setattr(agents, "Tree", lambda argv, cwd, stdin, chat=True, *env: started.append((argv, dict(*env))) or
                        REAL_TREE([sys.executable, FAKE_CHAT, *argv], cwd, stdin, chat, *env))
    pay.use("codex"), pay.use("claude")
    r = chat(pay, chat_cwd, tmp_path, kind)
    r.post("@Codex @Claude 你好", mode="relay")
    assert sorted(m["from"] for m in ai(settle(r))) == ["claude", "codex"], r.store.all()
    for argv, env in started:
        check({"args": argv, "env": list(env)}, argv[0])
        assert env[KEYS[argv[0]]] == {"codex": SECRET, "claude": OTHER}[argv[0]]
    assert {a[0]: a[-2:] for a, _ in started}["claude"] == ["--max-budget-usd", "2.5000"]
    assert pay.state("claude")["today"] == 0.01 and pay.state("codex")["today"] == pytest.approx((20 * 1.25 + 4 * 10) / 1_000_000)
    pay.use("codex", False), pay.use("claude", False)
    started.clear()
    r.post("@Codex 你好")  # 从下一次调用开始生效
    assert ai(settle(r)) and [env for _, env in started] == [{}]


def test_new_codex_home_only_gets_the_nexus_server(tmp_path):
    """用 API 的 Codex 不加载项目的 .codex/config.toml：只抄 nexus 服务，别的服务和设置都不带。"""
    (tmp_path / ".codex").mkdir()
    (home := tmp_path / "home").mkdir()
    source = tmp_path / ".codex" / "config.toml"
    spend._mcp(tmp_path, home)  # 没有这个文件：什么都不写
    assert not list(home.iterdir())
    source.write_text('model = "x"\n[mcp_servers.other]\ncommand = "o"\n[mcp_servers.nexus]\ncommand = "C:/a \\"b\\"/py.exe"\nargs = ["-P", "中文"]\n'
                      'env_vars = ["NEXUS_CHAT"]\nstartup_timeout_sec = 20\n[mcp_servers.nexus.env]\nNEXUS_AGENT = "codex"\n', encoding="utf-8")
    spend._mcp(tmp_path, home)
    assert tomllib.loads((home / "config.toml").read_text(encoding="utf-8")) == {"mcp_servers": {"nexus": {
        "command": 'C:/a "b"/py.exe', "args": ["-P", "中文"], "env_vars": ["NEXUS_CHAT"], "startup_timeout_sec": 20, "env": {"NEXUS_AGENT": "codex", "NEXUS_API": "1"}}}}
    for bad in ("not toml = = 1", "mcp_servers = 1", "[mcp_servers]\nnexus = 1"):
        source.write_text(bad, encoding="utf-8")
        with pytest.raises(NexusError, match="nexus 服务.*没有启动 Codex"):
            spend._mcp(tmp_path, home)


# ---------- 切换：只有本人，记进安全事件 ----------


def test_choosing_over_http_is_recorded_and_checked(owner, dbp, nexus_data, cipher):  # noqa: F811
    ids = [owner.post("/api/connections", json=body).json()["connections"][-1]["id"] for body in (CODEX, CLAUDE)]
    use = lambda cli, made: owner.post("/api/connections/use", json={"cli": cli, "connection": made})  # noqa: E731
    got = use("codex", ids[0]).json()
    assert got == {"api": True, "problem": "", "connection": ids[0], "name": "我的 OpenAI", "model": CODEX["model"], "limit": 5, "today": 0, "unknown": 0, "freed": 0, "running": 0, "left": 5,
                   "full": False}
    assert owner.get("/api/auto/state").json()["api"]["codex"] == {**got, "until": None}
    assert "不能删除" in (text := error(owner.post(f"/api/connections/{ids[0]}/delete"))) and "改回会员登录" in text
    assert use("codex", None).json() == {"api": False, "problem": ""}
    assert [(e["action"], e["detail"]) for e in events(dbp, "api_use")] == [("api_use", "Codex 改用 API 接入「我的 OpenAI」"), ("api_use", "Codex 改用会员登录")]
    for bad in ({"cli": "agy", "connection": ids[0]}, {"cli": "codex"}, {"cli": "codex", "connection": "1"}, {"cli": "codex", "connection": True}, {"cli": ["codex"], "connection": None}):
        assert "connection 只能是" in error(owner.post("/api/connections/use", json=bad)), bad
    assert "是给 Claude Code 用的，不能给 Codex 用" in error(use("codex", ids[1]))
    assert "没有这个 API 接入" in error(use("codex", 99))
    assert owner.post(f"/api/connections/{ids[0]}/delete").status_code == 200  # 改回以后就能删
    assert len(events(dbp, "api_use")) == 2 and not spend.state(nexus_data, "codex")["api"]


def test_nothing_changes_when_the_event_cannot_be_written(pay, monkeypatch):
    def broken(action, detail):
        raise NexusError("任务库写不了")

    monkeypatch.setattr(pay.store, "record", broken)
    with pytest.raises(NexusError, match="任务库写不了"):
        pay.use("codex")
    assert not pay.state()["api"]


def test_running_call_keeps_its_connection(pay, tmp_path):
    """切换从下一次调用开始：已经准备好的照旧，费用也记在原来的接入上。"""
    pay.use("codex")
    with spend.start(pay.root, "codex", "general", 5, tmp_path, tmp_path, tmp_path, "x") as call:
        pay.use("codex", False)
        assert call.env["CODEX_API_KEY"] == SECRET and pay.state() == {"api": False, "problem": ""}
        call.tree = SimpleNamespace()
        call._finish(json.dumps({"type": "turn.completed", "usage": USAGE}))
    pay.use("codex")
    assert pay.state()["today"] == pytest.approx(USD)


# ---------- 验收标准 3：每日上限 ----------


def test_full_day_waits_and_continues_the_next_day(pay, make, project, dbp, tmp_path, monkeypatch):  # noqa: F811
    pay.use("codex")
    pay.spent("codex", 5)
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    auto = make(reviewer_order=["codex"])
    tid = to_review(dbp, project)
    for _ in range(2):
        waits(auto, tmp_path)
    assert pay.state()["full"] and pay.launched == [] and auto.status()["global"]["runs"] == 0
    tomorrow(monkeypatch)
    assert not pay.state()["full"] and auto.tick() == "codex review T-001" and status(dbp, tid) == "approve"  # 不用人点「继续」
    assert auto.status()["tasks"]["T-001"]["rounds"] == 1 and pay.state()["today"] == pytest.approx(USD)


def test_named_reviewer_waits_too_and_a_higher_limit_continues_today(pay, first_md, make, tmp_path, monkeypatch):  # noqa: F811
    pay.use("codex")
    pay.spent("codex", 5)
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    auto = make()
    starter.create(auto, {"title": "指定评审者", "spec": "## 验收标准\n- 无", "implementer": "claude", "reviewer": "codex", "auto_start": True})
    assert auto.tick() == "claude first T-001"
    waits(auto, tmp_path, 1)
    pay.store.edit(pay.ids["codex"], {**{k: CODEX[k] for k in ("name", "model", "prices")}, "daily_usd": 6})
    assert auto.tick() == "codex review T-001"


def test_limit_reached_after_choosing_still_does_not_start(pay, make, project, dbp, tmp_path, monkeypatch):  # noqa: F811
    """选人时还没到，启动前别的项目刚用完：照样不启动、不占次数。"""
    pay.use("codex")
    auto = make(reviewer_order=["codex"])
    to_review(dbp, project)
    before = pay.state()
    pay.spent("codex", 5)
    monkeypatch.setattr(spend, "state", lambda root, cli: before if cli == "codex" else {"api": False, "problem": ""})
    waits(auto, tmp_path)
    assert pay.launched == [] and len(rows(pay.root)) == 1


def test_claude_stopped_by_the_budget_is_released_and_continues_the_next_day(pay, make, project, dbp, tmp_path, monkeypatch):  # noqa: F811
    pay.use("claude")
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "claim+quota")
    monkeypatch.setenv("FAKE_AUTO_QUOTA", json.dumps({"type": "result", "subtype": "error_max_budget_usd", "is_error": True, "total_cost_usd": 2.4999}))
    auto = make()
    tid = to_review(dbp, project)
    assert auto.tick() == "codex review T-001" and auto.tick() == "claude implement T-001"
    assert status(dbp, tid) == "todo" and quota.active(dbp) == {} and pay.state("claude")["full"]  # 释放了；不标会员限流
    assert (st := auto.status()["tasks"]["T-001"])["paused"] == "" and st["rounds"] == 1
    waits(auto, tmp_path, 2)
    tomorrow(monkeypatch)
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    assert auto.tick() == "claude implement T-001" and status(dbp, tid) == "review"


def test_chat_explains_the_limit(pay, tmp_path):
    pay.use("codex")
    pay.spent("codex", 5.25)
    r = chat(pay, tmp_path, tmp_path)
    r.post("@Codex 你好")
    [said] = [m["text"] for m in settle(r) if m["from"] == SYSTEM]
    assert "「我的 OpenAI」今天的费用到了每日上限（约 $5.25 / $5），没有启动，明天自动恢复" in said and pay.launched == []


def test_two_projects_at_the_same_time_add_up(pay, projects, tmp_path, monkeypatch):  # noqa: F811
    """两个项目同时用同一个接入：先结束的记实际费用，另一个中途停止、拿不到用量，按它启动时剩下的额度算。"""
    switch(pay.root, True)
    pay.use("codex")
    pay.spent("codex", 1)
    pay.spent("codex", 4, day=(DAY - timedelta(1)).isoformat())  # 昨天的不算
    a, b = projects("alpha"), projects("beta")
    review(a), review(b)
    monkeypatch.setenv("FAKE_AUTO_CODEX", "hang")
    done = in_background(a, monkeypatch, tmp_path)
    assert (pay.state()["running"], pay.state()["today"]) == (1, 1)
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    assert tick(b, monkeypatch) == "codex review T-001"
    assert (st := pay.state())["running"] == 1 and st["today"] == pytest.approx(1 + USD) and not st["full"]
    a.stop()
    assert done.wait(WAIT)
    st = pay.state()
    assert (st["running"], st["unknown"], st["left"], st["full"]) == (0, 1, 0, True) and st["today"] == pytest.approx(1 + USD)
    assert {Path(r["project"]).name: r["state"] for r in rows(pay.root)[2:]} == {"alpha": "unknown", "beta": "done"}
    assert a.board_status()["api"] == b.board_status()["api"]  # 所有项目看到的一样
    assert a.status()["tasks"]["T-001"]["calls"] == {"1-codex.log": ["「我的 OpenAI」· 拿不到用量，按 $4.0000 算 · 模型 " + CODEX["model"]]}


@pytest.mark.skipif(os.name != "nt", reason="并发创建费用库依赖 Windows 的改名行为：目标文件已存在时不覆盖")
def test_many_calls_finishing_together_are_all_counted(pay, tmp_path):
    pay.use("codex")

    def one(i: int) -> None:
        with spend.start(pay.root, "codex", "general", 5, tmp_path, tmp_path / f"p{i % 2}", tmp_path, "x") as call:
            call.tree = SimpleNamespace()
            call._finish(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 100_000, "output_tokens": 0}}))

    together(*(lambda i=i: one(i) for i in range(8)))
    st = pay.state()
    assert st["today"] == pytest.approx(8 * 0.125) and (st["unknown"], st["running"]) == (0, 0) and len(rows(pay.root)) == 8


# ---------- 验收标准 4：会员额度用完 ----------


def run_out(root: Path, dbp: Path) -> None:
    """会员额度用完的三种记号：任务库里自动标的、各项目共用的、账号额度的查询结果。"""
    until = later(hours=3)
    nx.set_agent_limit(dbp, "codex", until, quota.MEMO)
    shared._write(root / "agent-limits.json", {"codex": {"until": until, "memo": quota.MEMO, "project": "x"}})
    shared._write(root / "usage-codex.json", {"windows": {"5h": {"remaining": 0, "reset": until}}, "until": until, "at": 1, "checked": 1})


def test_member_quota_does_not_stop_the_connection_and_counts_again_after_changing_back(pay, make, project, dbp, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    auto = make(reviewer_order=["codex"])
    tid = to_review(dbp, project)
    run_out(pay.root, dbp)
    waits(auto, tmp_path)
    pay.use("codex")
    st = auto.board_status()
    assert st["api"]["codex"]["until"] is None and st["limited"] == {}  # 会员额度不挡它，页面也不写在等它恢复
    pay.use("codex", False)
    waits(auto, tmp_path)
    pay.use("codex")
    assert auto.tick() == "codex review T-001" and status(dbp, tid) == "approve"


def test_manual_limit_still_applies(pay, make, project, dbp, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    pay.use("codex")
    auto = make(reviewer_order=["codex"])
    to_review(dbp, project)
    run_out(pay.root, dbp)
    nx.set_agent_limit(dbp, "codex", until := later(hours=1), "我先不用它")
    shared._write(pay.root / "agent-limits.json", {})
    st = auto.board_status()
    assert st["api"]["codex"]["until"] == until and st["limited"]["codex"] == {"until": until, "auto": False, "origin": ""}
    assert auto.tick() is None and calls(tmp_path) == [] and "限流" in auto.status()["tasks"]["T-001"]["paused"]  # 和以前一样等人处理


def test_mcp_does_not_suggest_handing_off(dbp, monkeypatch):
    monkeypatch.setattr(mcp_server, "_config", lambda: SimpleNamespace(db=dbp, agent="codex", stale_min=45, project=ROOT))
    nx.set_agent_limit(dbp, "codex", later(hours=3), quota.MEMO)
    monkeypatch.delenv("NEXUS_API", raising=False)
    assert "建议先 handoff" in mcp_server.list_tasks()
    monkeypatch.setenv("NEXUS_API", "1")
    assert "限流" not in mcp_server.list_tasks()


def test_no_reminder_about_member_quota(pay, make, project, dbp, fake_gh):  # noqa: F811
    notify_toml(project)
    auto = make()
    run_out(pay.root, dbp)
    pay.use("codex")
    n = notifier(auto)
    n.sync()
    assert opened(fake_gh) == []
    pay.use("codex", False)
    n.sync()
    [issue] = opened(fake_gh)
    assert "Codex 额度用完" in issue["title"]


# ---------- 验收标准 5：算不清花了多少时不当作 0 ----------


def bad_usage(kind: str) -> dict | None:
    return {"none": None, "text": {"input_tokens": "1", "output_tokens": 1}, "negative": {"input_tokens": -1, "output_tokens": 1}, "half": {"input_tokens": 1}}[kind]


@pytest.mark.parametrize("kind", ["none", "text", "negative", "half"])
def test_call_without_usage_uses_up_the_day(pay, make, project, dbp, tmp_path, monkeypatch, kind):  # noqa: F811
    pay.use("codex")
    monkeypatch.setenv("FAKE_AUTO_USAGE_CODEX", json.dumps(bad_usage(kind)))
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    auto = make(reviewer_order=["codex"])
    to_review(dbp, project)
    assert auto.tick() == "codex review T-001"
    st = pay.state()
    assert (st["today"], st["unknown"], st["left"], st["full"], st["problem"]) == (0, 1, 0, True, "")
    assert auto.status()["tasks"]["T-001"]["calls"] == {"1-codex.log": ["「我的 OpenAI」· 拿不到用量，按 $5.0000 算 · 模型 " + CODEX["model"]]}
    assert auto.tick() == "claude implement T-001"  # 另一家照常
    waits(auto, tmp_path, 2)
    with pytest.raises(spend.Full, match="另有 1 次拿不到用量，按当时剩下的额度全部用完算"):
        spend.start(pay.root, "codex", "general", 5, tmp_path, tmp_path, tmp_path, "x")


QUOTA = {"type": "error", "message": "You exceeded your current quota, please check your plan and billing details."}
DENIED = {"type": "turn.failed", "error": {"message": "status 401 Unauthorized"}}


@pytest.mark.parametrize("event, why", [(QUOTA, "exceeded your current quota"), (DENIED, "401 Unauthorized")], ids=["quota", "denied"])
def test_error_without_usage_is_not_free(pay, make, project, dbp, tmp_path, monkeypatch, event, why):  # noqa: F811
    """启动以后只报了错、没有用量：当作拿不到用量，当天不再启动；错误原因照常写明。"""
    pay.use("codex")
    pay.spent("codex", 1)
    monkeypatch.setenv("FAKE_AUTO_CODEX", "quota")  # 原样输出下面这一条，退出码 1
    monkeypatch.setenv("FAKE_AUTO_QUOTA", json.dumps(event))
    auto = make(reviewer_order=["codex"])
    tid = to_review(dbp, project)
    assert auto.tick() == "codex review T-001"
    st, task = pay.state(), auto.status()["tasks"]["T-001"]
    assert (st["today"], st["unknown"], st["left"], st["full"]) == (1, 1, 0, True)
    assert [(r["state"], r["usd"], r["room"]) for r in rows(pay.root)[1:]] == [("unknown", None, 4)]
    assert why in task["paused"] and why in auto.read_log("T-001", "1-codex.log")
    assert task["calls"] == {"1-codex.log": ["「我的 OpenAI」· 拿不到用量，按 $4.0000 算 · 模型 " + CODEX["model"]]}
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    auto.resume("T-001")
    waits(auto, tmp_path, 1)  # 人点了「继续」，同一天也不启动
    with pytest.raises(spend.Full, match="另有 1 次拿不到用量"):
        spend.start(pay.root, "codex", "general", 5, tmp_path, tmp_path, tmp_path, "x")
    assert len(pay.launched) == 1
    tomorrow(monkeypatch)
    assert auto.tick() == "codex review T-001" and status(dbp, tid) == "approve"


# ---------- T-144：改好密钥、余额或模型名以后，当天还能再试 ----------


NEW_KEY = SECRET[:-4] + "9876"  # 假密钥


def renew(pay, how: str, cli: str = "codex") -> None:
    """换密钥，或者点「修改」原样再保存一次（充值以后就这样做）。"""
    if how == "key":
        pay.store.change_key(pay.ids[cli], {"key": NEW_KEY})
    else:
        pay.store.edit(pay.ids[cli], {k: {"codex": CODEX, "claude": CLAUDE}[cli].get(k) for k in ("name", "model", "daily_usd", "prices")})


@pytest.mark.parametrize("how", ["key", "edit"])
def test_wrong_key_fills_the_day_until_the_connection_is_changed(pay, make, project, dbp, tmp_path, monkeypatch, how):  # noqa: F811
    """密钥填错，失败一次就占满额度：不改就一直不启动；换密钥或修改以后当天能再启动，次数还在，算得出的费用不变。"""
    pay.use("codex")
    pay.spent("codex", 1)
    monkeypatch.setenv("FAKE_AUTO_CODEX", "quota")
    monkeypatch.setenv("FAKE_AUTO_QUOTA", json.dumps(DENIED))
    auto = make(reviewer_order=["codex"])
    tid = to_review(dbp, project)
    assert auto.tick() == "codex review T-001" and pay.state()["full"]
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    auto.resume("T-001")
    waits(auto, tmp_path, 1)  # 没有换密钥：点了「继续」也不启动
    with pytest.raises(spend.Full, match="改好后换密钥，或者点「修改」再保存一次"):
        spend.start(pay.root, "codex", "general", 5, tmp_path, tmp_path, tmp_path, "x")
    renew(pay, how)
    st = pay.state()
    assert (st["today"], st["unknown"], st["freed"], st["left"], st["full"]) == (1, 1, 1, 4, False)
    assert auto.tick() == "codex review T-001" and status(dbp, tid) == "approve"
    assert pay.launched[-1] == ("codex", NEW_KEY if how == "key" else SECRET)
    st = pay.state()
    assert st["today"] == pytest.approx(1 + USD) and (st["unknown"], st["freed"]) == (1, 1)
    assert auto.status()["tasks"]["T-001"]["calls"]["1-codex.log"][0].startswith("「我的 OpenAI」· 拿不到用量，按 $4.0000 算")  # 以前的调用记录不改


@pytest.mark.parametrize("how", ["key", "edit"])
def test_changing_the_connection_keeps_computed_costs(pay, tmp_path, how):
    """算得出的费用不会清掉：花满了的，换密钥、修改以后仍然不启动，提示里也不说换密钥就行。"""
    pay.use("codex")
    pay.spent("codex", 3), pay.spent("codex", 2)
    before = rows(pay.root)
    renew(pay, how)
    assert rows(pay.root) == before and (st := pay.state())["today"] == 5 and st["full"]
    with pytest.raises(spend.Full) as e:
        spend.start(pay.root, "codex", "general", 5, tmp_path, tmp_path, tmp_path, "x")
    assert "换密钥" not in str(e.value) and "拿不到用量" not in str(e.value)


def test_only_unknown_calls_of_this_connection_today_are_released(pay, tmp_path):
    """别的接入、以前的日子、还在运行的都不动；过了最晚结束时间还没有结果的一起放开。换密钥以后又失败的照样占用。"""
    pay.use("codex"), pay.use("claude")
    yesterday, soon = (DAY - timedelta(1)).isoformat(), datetime.now().timestamp() + 600
    pay.spent("codex", 1, state="unknown"), pay.spent("codex", 1, state="running", until=1), pay.spent("codex", 1.5, state="running", until=soon)
    pay.spent("codex", 5, day=yesterday, state="unknown"), pay.spent("claude", 1, state="unknown")
    renew(pay, "key")
    assert [r["room"] for r in rows(pay.root)] == [0, 0, 1.5, 5, 1]
    st = pay.state()
    assert (st["unknown"], st["freed"], st["running"], st["left"]) == (2, 2, 1, 5) and pay.state("claude")["freed"] == 0
    pay.spent("codex", 5, state="unknown")
    assert (st := pay.state())["full"] and (st["unknown"], st["freed"]) == (3, 2)
    with pytest.raises(spend.Full, match="另有 1 次拿不到用量"):  # 只数还占着额度的
        spend.start(pay.root, "codex", "general", 5, tmp_path, tmp_path, tmp_path, "x")


def test_nothing_is_released_when_the_change_fails(pay):
    pay.use("codex")
    pay.store.change_key(pay.ids["claude"], {"key": NEW_KEY})  # 还没有费用记录：照常能换，也不新建
    assert not (pay.root / "api" / "spend.db").exists()
    pay.spent("codex", 5, state="unknown")
    with pytest.raises(NexusError):
        pay.store.change_key(pay.ids["codex"], {"key": "太短"})
    assert pay.state()["full"]
    (pay.root / "api" / "spend.db").write_bytes(b"not a database" * 100)  # 费用记录坏了：不换，写明原因
    with pytest.raises(NexusError, match="内容损坏"):
        renew(pay, "key")
    assert pay.store.listing()["connections"][0]["last4"] == SECRET[-4:]


# ---------- T-149：换密钥、修改接入和放开额度，要么都成功，要么都不生效 ----------


class Breaks(sqlite3.Connection):
    """执行到以 at 开头的语句时出错，模拟磁盘写不进去。"""
    at = ""

    def execute(self, sql, *args):
        if self.at and sql.startswith(self.at):
            e = sqlite3.OperationalError("disk I/O error")
            e.sqlite_errorcode = sqlite3.SQLITE_IOERR
            raise e
        return super().execute(sql, *args)


@pytest.mark.parametrize("how", ["key", "edit"])
@pytest.mark.parametrize("step", ["ATTACH", "BEGIN", "UPDATE spend.calls", "UPDATE connections", "record", "COMMIT", "spend-locked", "api-locked"])
def test_change_and_release_happen_together_or_not_at_all(pay, monkeypatch, how, step):
    """每一步都失败一次：密钥、设置、占用的额度全部还是原来的，报错写明这一点；换一次能做成以后，两边一起变。"""
    pay.use("codex")
    pay.spent("codex", 5, state="unknown")
    pay.store.edit(pay.ids["claude"], {**{k: CLAUDE.get(k) for k in ("name", "model", "prices")}, "daily_usd": 3})  # 别的接入照常能改，不放开这一个的
    before = lambda: (pay.store.listing(), pay.store.reveal(pay.ids["codex"]), rows(pay.root))  # noqa: E731
    was = before()
    with monkeypatch.context() as m, closing(sqlite3.connect(pay.root / "api" / f"{step.partition('-')[0]}.db" if "-" in step else ":memory:", isolation_level=None)) as other:
        if "-" in step:
            m.setattr(api, "BUSY_SEC", 0.05)
            other.execute("BEGIN IMMEDIATE")  # 别的看板正在写，只读的不受影响
        elif step == "record":
            m.setattr(pay.store, "record", lambda *_: (_ for _ in ()).throw(NexusError("任务库写不了。")))
        else:
            m.setattr(Breaks, "at", step)
            real = sqlite3.connect
            m.setattr(api.sqlite3, "connect", lambda *args, **kw: real(*args, **kw, factory=Breaks))
        said = len(pay.said)
        with pytest.raises(NexusError) as e:
            renew(pay, how)
    assert str(e.value).count(api.KEPT) == 1 and "损坏" not in str(e.value)
    assert before() == was and pay.state()["full"]
    assert len(pay.said) == said + (step == "COMMIT")  # 只有写磁盘的最后一步失败时，安全事件已经记下了
    renew(pay, how)
    st = pay.state()
    assert (st["unknown"], st["freed"], st["left"], st["full"]) == (1, 1, 5, False)
    assert pay.store.reveal(pay.ids["codex"]) == (NEW_KEY if how == "key" else SECRET)


def test_damaged_records_do_not_blame_the_wrong_file(pay):
    """费用记录坏了时，不能叫人去删 api.db：里面有密钥。"""
    pay.spent("codex", 5, state="unknown")
    (pay.root / "api" / "spend.db").write_bytes(b"not a database" * 100)
    for how in ("key", "edit"):
        with pytest.raises(NexusError, match="费用记录 .*spend.db 内容损坏.*这次什么都没改") as e:
            renew(pay, how)
        assert "api.db" not in str(e.value)


def test_change_that_worked_is_not_reported_as_failed(pay, monkeypatch):
    """已经提交以后不再读文件：那时读不了，会把做成的报成没做成。"""
    monkeypatch.setattr(pay.store, "listing", lambda: (_ for _ in ()).throw(NexusError("读不了")))
    assert pay.store.change_key(pay.ids["codex"], {"key": NEW_KEY})["connections"][0]["last4"] == NEW_KEY[-4:]


def damage(what: str, pay, monkeypatch) -> str:
    """弄坏一样东西，返回不能启动的原因里应当有的话。"""
    folder = pay.root / "api"
    if what == "price":
        pay.sql("UPDATE connections SET input=0")
    elif what == "spend":
        (folder / "spend.db").write_bytes(b"not a database" * 100)
    elif what == "empty":
        (folder / "spend.db").write_bytes(b"")
    elif what == "amount":
        pay.spent("codex", 1)
        with spend._open(pay.root, write=True) as conn:
            conn.execute("UPDATE calls SET usd='x'")
    elif what == "choice":
        (folder / "use-codex.json").write_text('{"connection": 1', encoding="utf-8")
    elif what == "gone":
        pay.sql("DELETE FROM connections WHERE cli='codex'")
    elif what == "store":
        (folder / "api.db").write_bytes(b"not a database" * 100)
    elif what == "key":
        def refuse(name, data):
            raise OSError("错误码 5")
        monkeypatch.setattr(api, "_dpapi", refuse)
    return {"price": "单价缺失", "spend": "内容损坏", "empty": "内容损坏", "amount": "内容损坏", "choice": "不知道 Codex 该用会员登录还是 API",
            "gone": "已经不在了", "store": "内容损坏", "key": "解不开"}[what]


@pytest.mark.parametrize("what", ["price", "spend", "empty", "amount", "choice", "gone", "store", "key"])
def test_damaged_records_never_start_and_never_fall_back(pay, make, project, dbp, tmp_path, monkeypatch, what):  # noqa: F811
    pay.use("codex")
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    auto = make(reviewer_order=["codex"])
    to_review(dbp, project)
    why = damage(what, pay, monkeypatch)
    st = pay.state()
    assert st["api"] and why in st["problem"] and "today" not in st
    assert auto.tick() is None and calls(tmp_path) == [] and pay.launched == []  # 不启动，也没有用会员登录启动
    assert why in auto.status()["tasks"]["T-001"]["paused"] and auto.board_status()["api"]["codex"]["problem"] == st["problem"]
    r = chat(pay, tmp_path, tmp_path)
    r.post("@Codex 你好")
    assert [why in m["text"] for m in settle(r) if m["from"] == SYSTEM] == [True] and calls(tmp_path) == []
    pay.use("codex", False)  # 改回会员登录不靠这些文件
    auto.resume("T-001")
    assert auto.tick() == "codex review T-001" and "CODEX_API_KEY" not in calls(tmp_path)[0]["env"]


def test_same_number_in_a_rebuilt_file_is_not_the_chosen_connection(pay):
    pay.use("codex")
    pay.sql("UPDATE connections SET created='2020-01-01T00:00:00+00:00'")
    assert "已经不在了" in pay.state()["problem"]


def test_calls_cut_off_by_a_closed_board_count_as_unknown(pay, tmp_path):
    """看板中断：还没有结果的，下次启动时、或者过了最晚结束时间以后，都当作拿不到用量。别的项目正在运行的不动。"""
    pay.use("codex")
    mine, other = (spend.start(pay.root, "codex", "general", 5, tmp_path, tmp_path / p, tmp_path, "x") for p in ("mine", "other"))
    assert pay.state()["running"] == 2
    spend.recover(pay.root, tmp_path / "mine")
    assert (st := pay.state())["running"] == 1 and st["unknown"] == 1 and st["full"]
    with spend._open(pay.root, write=True) as conn:
        conn.execute("UPDATE calls SET until=1")
    assert (pay.state()["running"], pay.state()["unknown"]) == (0, 2)
    for call in (mine, other):
        call.close()
    (pay.root / "api" / "spend.db").write_bytes(b"x" * 1000)
    spend.recover(pay.root, tmp_path)  # 损坏时看板照常启动


def test_recover_does_not_create_anything(nexus_data):
    spend.recover(nexus_data, nexus_data)
    assert not (nexus_data / "api").exists()


def test_not_started_leaves_no_record(pay, tmp_path, monkeypatch):
    pay.use("codex")

    def refuse(*args):
        raise NexusError("版本太旧，没有启动")

    monkeypatch.setattr(api, "launch", refuse)
    with pytest.raises(NexusError, match="版本太旧"):
        spend.start(pay.root, "codex", "general", 5, tmp_path, tmp_path, tmp_path, "x")
    assert rows(pay.root) == [] and pay.state()["left"] == 5


def lines(*objects) -> str:
    return "\n".join(json.dumps(o) for o in objects)


DONE, ITEM = {"type": "turn.completed", "usage": USAGE}, {"type": "item.completed", "item": {"type": "agent_message", "text": "x"}}


@pytest.mark.parametrize("cli, text, want", [
    ("claude", lines({"type": "result", "total_cost_usd": 0.5}), 0.5),
    ("claude", lines({"type": "assistant"}, {"type": "result", "is_error": True, "total_cost_usd": 0.7}), 0.7),  # 出错的也算
    ("claude", lines({"type": "result", "total_cost_usd": 0}), 0),
    ("claude", lines({"type": "result"}), None), ("claude", lines({"type": "assistant", "total_cost_usd": 9}), None),
    ("claude", '{"type": "result", "total_cost_usd": NaN}', None), ("claude", lines({"type": "result", "total_cost_usd": -1}), None),
    ("claude", "", None), ("claude", '{"type": "result", "total_co', None),
    ("codex", lines(ITEM, DONE), USD), ("codex", lines(DONE, ITEM, DONE), 2 * USD),
    ("codex", lines(DONE, ITEM) + '\n{"type": "turn.comp', USD),  # 中途停止：按已经输出的算
    ("codex", lines({"type": "turn.completed", "usage": {"input_tokens": 1_000_000, "output_tokens": 0}}), 1.25),  # 没报告缓存的按输入价
    ("codex", lines({"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 900, "output_tokens": 0}}), 100 * 0.125 / 1e6),
    ("codex", lines(DONE, {"type": "turn.completed"}), None), ("codex", lines(ITEM), None), ("codex", "", None),
    ("codex", lines(QUOTA), None), ("codex", lines(DENIED), None),  # 只有报错：不从错误文字推断没有费用
    ("codex", lines(DONE, QUOTA), USD),  # 报错之前有用量的照算
    ("codex", lines(ITEM, QUOTA), None), ("codex", lines({"type": "error", "message": "stream disconnected"}), None),
])
def test_cost_comes_only_from_reported_usage(cli, text, want):
    assert spend.cost({"cli": cli, "base_url": "", "input": 1.25, "cached": 0.125, "output": 10}, text) == (want if want is None else pytest.approx(want))


def test_only_the_result_field_counts_as_stopped_by_budget():
    assert spend.capped(lines({"type": "result", "subtype": "error_max_budget_usd"}))
    assert not spend.capped(lines({"type": "result", "result": "error_max_budget_usd"})) and not spend.capped("error_max_budget_usd")


def test_board_refreshes_when_spending_changes(pay, monkeypatch):
    seen = [spend.stamp(pay.root)]
    pay.use("codex")
    seen.append(spend.stamp(pay.root))
    pay.spent("codex", 1)
    seen.append(spend.stamp(pay.root))
    tomorrow(monkeypatch)
    seen.append(spend.stamp(pay.root))
    assert all(a != b for a, b in zip(seen, seen[1:])) and seen[-1] == spend.stamp(pay.root)


def test_notes_are_only_for_display(tmp_path):
    calls_log.note(log := tmp_path / "1-codex.log", "甲", "review", "codex", "m/X")
    calls_log.note(log, "乙", "implement", "claude", "")
    assert calls_log.shown(tmp_path) == {"calls": {"1-codex.log": ["甲 · 模型 m/X", "乙 · 默认模型"]}, "same_model": False,
                                         "models": {"review": {"agent": "codex", "model": "m/X"}, "implement": {"agent": "claude", "model": ""}}}
    calls_log.note(log, "丙", "implement", "claude", "x")  # 不看大小写和前面的「厂商/」
    assert calls_log.shown(tmp_path)["same_model"] is True
    (tmp_path / "calls.json").write_text('{"a": 1, "b": ["x"], "c": [2]}', encoding="utf-8")
    assert calls_log.shown(tmp_path) == {"calls": {"b": ["x"]}}  # 以前的记录没有模型
    for bad in ('{"models": []}', '{"models": {"review": "x", "implement": {"agent": 1, "model": "x"}, "other": {"agent": "a", "model": "b"}}}', "["):
        (tmp_path / "calls.json").write_text(bad, encoding="utf-8")
        assert calls_log.shown(tmp_path) == {} == calls_log.shown(tmp_path / "none"), bad


def test_code_budget():
    """CONFIRMED.md「英文界面」（2026-12-30）：nexus/spend.py 不超过 420 行。"""
    assert len(Path(spend.__file__).read_text(encoding="utf-8").splitlines()) <= 420
