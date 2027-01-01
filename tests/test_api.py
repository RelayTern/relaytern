"""API 接入（T-140，nexus/api.py）：加密保存、只给最后 4 位、只有本人能改、填错时写明哪一项、文件出问题时的提示。"""

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from nexus import api, asks, auth
from nexus import db as nx
from tests.conftest import board
from tests.test_auth import app  # noqa: F401  fixture
from tests.test_keys import bearer, browser, events, make_key

SECRET, OTHER = "test-key-" + "Zq7" * 9 + "-WXYZ", "test-key-" + "Rm4" * 9 + "-7788"  # 假密钥
PRICES = {"input": 1.25, "cached": 0.125, "output": 10}
CODEX = {"name": "我的 OpenAI", "cli": "codex", "key": SECRET, "model": "gpt-x/1:a_b.c-d", "daily_usd": 5, "prices": PRICES}
CLAUDE = {"name": "Anthropic", "cli": "claude", "key": OTHER, "model": None, "daily_usd": 2.5, "prices": None}
KINDS = ("api_add", "api_edit", "api_key", "api_delete")


@pytest.fixture
def owner(app):  # noqa: F811
    return board(app)


def make(client, body=CODEX) -> int:
    r = client.post("/api/connections", json=body)
    assert r.status_code == 200, r.text
    return r.json()["connections"][-1]["id"]


def error(r, status=400) -> str:
    assert r.status_code == status and SECRET not in r.text and OTHER not in r.text, r.text
    return r.json()["error"]


def saved(client) -> list[dict]:
    return client.get("/api/connections").json()["connections"]


def files(*folders: Path) -> list[Path]:
    return [p for folder in folders for p in folder.rglob("*") if p.is_file()]


# ---------- 加密保存 ----------


@pytest.mark.skipif(os.name != "nt", reason="DPAPI 只有 Windows 有")
def test_key_is_encrypted_on_disk_and_readable_after_restart(owner, nexus_data, dbp, repo):
    first, second = make(owner), make(owner, CLAUDE)
    raw = (nexus_data / "api" / "api.db").read_bytes()
    assert "我的 OpenAI".encode() in raw  # 查的确实是存数据的文件
    for key in (SECRET, OTHER):
        for form in (key.encode(), key.encode("utf-16-le"), key[:12].encode()):
            assert not [p for p in files(nexus_data, dbp.parent, repo) if form in p.read_bytes()]
    again = api.Store(nexus_data)  # 重启看板：从文件重新读
    assert (again.reveal(first), again.reveal(second)) == (SECRET, OTHER)


@pytest.mark.skipif(os.name != "nt", reason="DPAPI 只有 Windows 有")
def test_changing_and_deleting_leaves_no_old_ciphertext(owner, nexus_data):
    made, path = make(owner), nexus_data / "api" / "api.db"

    def blob() -> bytes:
        with closing(sqlite3.connect(path)) as conn:
            return conn.execute("SELECT secret FROM connections").fetchone()[0]

    old = blob()
    assert old in path.read_bytes()
    [one] = owner.post(f"/api/connections/{made}/key", json={"key": OTHER}).json()["connections"]
    assert one["last4"] == OTHER[-4:] and api.Store(nexus_data).reveal(made) == OTHER
    new = blob()
    assert owner.post(f"/api/connections/{made}/delete").json() == {"connections": []}
    assert old not in path.read_bytes() and new not in path.read_bytes()
    assert make(owner) > made  # 编号不再用


def fail(*args):
    raise OSError("错误码 5")


@pytest.mark.parametrize("break_it, says", [
    (lambda m: m.setattr(api, "WINDOWS", False), "不是 Windows，没有保存"),
    (lambda m: m.setattr(api, "_dpapi", fail), "没能加密 API 密钥（错误码 5），没有保存"),
    (lambda m: m.setattr(api, "_dpapi", lambda name, data: b"other"), "没能加密 API 密钥（加密后解不开），没有保存"),
], ids=["not-windows", "refused", "cannot-decrypt"])
def test_nothing_is_saved_when_encryption_fails(owner, nexus_data, dbp, monkeypatch, break_it, says):
    monkeypatch.setattr(api, "WINDOWS", True)
    break_it(monkeypatch)
    assert says in error(owner.post("/api/connections", json=CODEX))
    assert saved(owner) == [] and not events(dbp, *KINDS)
    assert not [p for p in files(nexus_data, dbp.parent) if SECRET.encode() in p.read_bytes()]
    assert owner.get("/api/state").status_code == 200


@pytest.fixture
def cipher(monkeypatch):
    """不看加密本身的测试用：可以还原，但密文里没有原文。这样不是 Windows 也能跑。"""
    monkeypatch.setattr(api, "WINDOWS", True)
    monkeypatch.setattr(api, "_dpapi", lambda name, data: bytes(b ^ 0xA5 for b in data))


# ---------- 接口、事件、日志、报错里都没有密钥 ----------


def test_key_never_comes_back(app, owner, dbp, nexus_data, repo, cipher, capfd, caplog):  # noqa: F811
    made = make(owner)
    [one] = saved(owner)
    assert one == {"id": made, "name": "我的 OpenAI", "cli": "codex", "model": CODEX["model"], "daily_usd": 5, "last4": "WXYZ", "created": one["created"],
                   "prices": PRICES, "problem": "", "base_url": ""}
    path, base = f"/api/connections/{made}", {k: v for k, v in CODEX.items() if k not in ("key", "cli")}
    as_text = {"headers": {"Content-Type": "application/json"}}
    replies = [owner.post(path + "/edit", json={**base, "daily_usd": 6}), owner.post(path + "/key", json={"key": SECRET}), owner.post("/api/connections", json=CODEX)]
    replies += [owner.post(path + "/edit", json={**base, "name": SECRET}), owner.post(path + "/edit", json={**base, "model": SECRET}),  # 填错了格子
                owner.post("/api/connections", json={**CODEX, "name": "另一个", "model": SECRET}), owner.post("/api/connections", json={**CODEX, "cli": SECRET}),
                owner.post("/api/connections", json={**CODEX, "daily_usd": SECRET, "prices": SECRET}), owner.post(path + "/key", json={"key": [SECRET]}),
                owner.post(path + "/key", json={"key": SECRET + " x"}), owner.post("/api/connections/x/key", json={"key": SECRET})]
    for body in (json.dumps(SECRET), json.dumps([CODEX]), json.dumps(CODEX)[:-1], SECRET, "", "[" * 100_000):  # 不是对象、写了一半、不是 JSON
        for where in ("/api/connections", path + "/edit", path + "/key"):
            replies.append(owner.post(where, content=body, **as_text))
            assert replies[-1].status_code == 400, (where, body[:20])
    _, key = make_key(app, "Jarvis", *auth.GRANTS)
    replies.append(bearer(app, key).post("/api/connections", json=CODEX))
    for route in app.routes:  # 所有不带参数的读取接口；事件流不会结束，另外由事件本身检查
        if "GET" in (getattr(route, "methods", None) or ()) and "{" not in route.path and "stream" not in route.path:
            replies.append(owner.get(route.path))
    replies += [owner.post(path + "/delete"), owner.get("/api/security/overview")]
    assert len(replies) > 40 and not [r.request.url.path for r in replies if SECRET in r.text or SECRET in str(r.headers)]
    assert SECRET not in str(events(dbp)) and SECRET not in str(asks.listing(dbp))
    assert not [p for p in files(nexus_data, dbp.parent, repo) if SECRET.encode() in p.read_bytes()]
    printed = capfd.readouterr()
    assert SECRET not in printed.out + printed.err + caplog.text


def test_each_change_leaves_one_event_with_only_the_name(owner, dbp, cipher):
    made = make(owner)
    path = f"/api/connections/{made}"
    assert owner.post(path + "/edit", json={**CODEX, "model": "", "daily_usd": 9}).status_code == 200  # 改的时候带了 key 也不看
    assert owner.post(path + "/edit", json={"name": "新名字", "model": "m", "daily_usd": 9, "prices": PRICES}).status_code == 200
    assert owner.post(path + "/key", json={"key": OTHER}).status_code == 200
    assert owner.post(path + "/delete").status_code == 200
    want = [("api_add", "添加 API 接入「我的 OpenAI」"), ("api_edit", "修改 API 接入「我的 OpenAI」"), ("api_edit", "修改 API 接入「我的 OpenAI」，改名为「新名字」"),
            ("api_key", "更换 API 接入「新名字」的密钥"), ("api_delete", "删除 API 接入「新名字」")]
    assert [(e["action"], e["detail"]) for e in events(dbp)] == want and {(e["actor"], e["via"]) for e in events(dbp)} == {("human", None)}
    assert [(e["type"], e["detail"]) for e in owner.get("/api/security/overview").json()["events"]] == want[::-1]


def test_nothing_changes_when_the_event_cannot_be_written(nexus_data, cipher):
    broken = []

    def record(action, detail):
        if broken:
            raise nx.NexusError("任务库写不了")

    store = api.Store(nexus_data, record)
    made = store.add(CODEX)["connections"][0]["id"]
    broken.append(1)
    before = store.listing()
    for change in (lambda: store.add(CLAUDE), lambda: store.edit(made, {**CODEX, "daily_usd": 1}), lambda: store.change_key(made, {"key": OTHER}), lambda: store.delete(made)):
        with pytest.raises(nx.NexusError, match="任务库写不了"):
            change()
    assert store.listing() == before and store.reveal(made) == SECRET


# ---------- 只有本人能做 ----------


def test_keys_are_refused_even_with_every_grant(app, owner, dbp, cipher):  # noqa: F811
    made, (_, key) = make(owner), make_key(app, "Jarvis", *auth.GRANTS)
    before, seen = saved(owner), len(events(dbp))
    for c in (bearer(app, key), browser(app, key)):
        assert saved(c) == before  # 能看，和本人看到的一样没有原文
        for path in ("/api/connections", "/api/connections/use", *(f"/api/connections/{made}/{what}" for what in ("edit", "key", "delete", "try"))):
            assert auth.rule("POST", path) == auth.OWNER
            assert error(c.post(path, json=CLAUDE), 403) == "这个操作只有本人能做。什么都没做。"
    assert saved(owner) == before and len(events(dbp)) == seen
    assert [(a["name"], a["missing"]) for a in owner.get("/api/state").json()["asks"]] == [("管理 API 接入", "只有本人能做")]
    make(owner, CLAUDE)  # 本人做成一次就去掉
    assert owner.get("/api/state").json()["asks"] == []


# ---------- 填错的 ----------


@pytest.mark.parametrize("change, says", [
    *(({"daily_usd": v}, "每日费用上限") for v in (None, 0, -1, "5", True, [], float("nan"), float("inf"), 1e9, 10**400)),
    *(({"prices": {**PRICES, k: v}}, label) for k, label in api.PRICES.items() for v in (None, 0, -0.1, "1", True, float("nan"), 1e9)),
    *(({"prices": v}, "输入单价") for v in (None, [], "1", {})),
    *(({"model": v}, "模型名") for v in ("-m", "--model", "a b", "模型", "a;b", "a\n", "a\"b", "a%b", "x" * 101, 1, ["a"], "sk-something")),
    *(({"name": v}, "名字") for v in (None, "", "  ", 1, "长" * 21, "a\x00b", "a\u200bb", "sk-something")),
    *(({"cli": v}, "给谁用") for v in (None, "", "agy", "Codex", ["codex"], {})),
    *(({"key": v}, "API 密钥") for v in (None, "", "short", "x" * 19, "a b" * 10, "密钥" * 20, 1, "x" * 513)),
])
def test_wrong_values_name_the_item(owner, dbp, cipher, change, says):
    if "model" in change and change["model"] == "a\n":
        change = {"model": "a\nb"}  # 首尾的空白会去掉，中间的不行
    r = owner.post("/api/connections", content=json.dumps({**CODEX, **change}), headers={"Content-Type": "application/json"})  # json= 不收 NaN
    text = error(r)
    assert says + "：" in text, text
    assert [label for label in ("每日费用上限", "输入单价", "缓存输入单价", "输出单价", "模型名", "名字", "给谁用", "API 密钥") if f"；{label}：" in f"；{text}"][0] == says  # 没错的不写
    assert saved(owner) == [] and not events(dbp, *KINDS)


def test_every_wrong_item_is_listed_and_edit_checks_too(owner, cipher):
    made = make(owner)
    before = saved(owner)
    text = error(owner.post(f"/api/connections/{made}/edit", json={"name": "", "model": "-x", "daily_usd": 0, "prices": {"input": 1}}))
    for label in ("名字", "模型名", "每日费用上限", "缓存输入单价", "输出单价"):
        assert label + "：" in text
    assert "；输入单价" not in text
    assert error(owner.post(f"/api/connections/{made}/edit", json={**CODEX, "cli": "claude"})).startswith("给谁用：添加以后不能改")
    assert "API 密钥：" in error(owner.post(f"/api/connections/{made}/key", json={}))
    assert saved(owner) == before


def test_claude_needs_no_prices_and_names_are_unique(owner, cipher):
    assert "单价：只有给 Codex 用的才填" in error(owner.post("/api/connections", json={**CLAUDE, "prices": PRICES}))
    first, second = make(owner, CLAUDE), make(owner)
    one = saved(owner)[0]
    assert (one["cli"], one["model"], one["prices"], one["daily_usd"]) == ("claude", "", None, 2.5)
    assert "名字：已经有叫" in error(owner.post("/api/connections", json={**CODEX, "name": " anthropic "}))
    assert "名字：已经有叫" in error(owner.post(f"/api/connections/{second}/edit", json={**CODEX, "name": "ANTHROPIC"}))
    assert owner.post(f"/api/connections/{first}/edit", json={"name": "anthropic", "daily_usd": 1}).status_code == 200  # 只改自己的大小写
    for what in ("edit", "key", "delete", "try"):
        assert "没有这个 API 接入" in error(owner.post(f"/api/connections/99/{what}", json={**CODEX, "key": OTHER}))


def test_key_cannot_hide_in_the_shown_fields(owner, cipher):
    key = "k" * 20
    assert "里面不能有 API 密钥" in error(owner.post("/api/connections", json={**CODEX, "key": key, "name": key}))
    assert "里面不能有 API 密钥" in error(owner.post("/api/connections", json={**CODEX, "key": key, "model": f"x/{key}"}))
    made = make(owner, {**CODEX, "model": SECRET + "/2", "key": OTHER})
    assert "里面不能有 API 密钥" in error(owner.post("/api/connections", json=CODEX | {"model": SECRET, "name": "x"}))
    r = owner.post(f"/api/connections/{made}/key", json={"key": SECRET})  # 换成的密钥正好写在模型名里
    assert r.status_code == 400 and "里面不能有 API 密钥" in r.json()["error"]


# ---------- 文件出问题 ----------


def everything(client, made) -> list:
    path = f"/api/connections/{made}"
    return [client.get("/api/connections"), client.post("/api/connections", json=CLAUDE), client.post(path + "/edit", json=CODEX),
            client.post(path + "/key", json={"key": OTHER}), client.post(path + "/delete"), client.post(path + "/try")]


def still_works(client) -> None:  # 别的都不受影响：登录、任务、群聊、自动流转
    assert client.post("/api/tasks", json={"title": "t", "spec": "s"}).status_code == 200
    for path in ("/", "/api/state", "/api/auto/state", "/api/chat/state", "/api/auth/keys"):
        assert client.get(path).status_code == 200, path


@pytest.mark.parametrize("damage", ["garbage", "cut", "table"])
def test_damaged_file_is_explained_and_board_still_starts(app, owner, nexus_data, repo, dbp, cipher, damage):  # noqa: F811
    from nexus import config, web
    made, path = make(owner), nexus_data / "api" / "api.db"
    if damage == "garbage":
        path.write_bytes(b"not a database" * 100)
    elif damage == "cut":
        path.write_bytes(path.read_bytes()[:5000])
    else:
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("DROP TABLE connections")
            conn.execute("CREATE TABLE connections(id INTEGER)")
    before = path.read_bytes()
    for client in (owner, board(web.create_app(config.Config(project=repo, db=dbp, agent=None, stale_min=45, web_port=8765)))):  # 开着的看板、重新启动的看板
        for r in everything(client, made):
            text = error(r)
            assert "内容损坏" in text and "api.db" in text and "会员登录方式不受影响" in text, text
        still_works(client)
    assert path.read_bytes() == before and not events(dbp, "api_edit", "api_key", "api_delete")  # 不自动删，由人处理


def test_locked_file_is_explained(owner, nexus_data, cipher, monkeypatch, dbp):
    monkeypatch.setattr(api, "BUSY_SEC", 0.05)
    made = make(owner)
    with closing(sqlite3.connect(nexus_data / "api" / "api.db", isolation_level=None)) as conn:
        conn.execute("BEGIN EXCLUSIVE")
        for r in everything(owner, made):
            text = error(r)
            assert "被别的程序占用" in text and "稍后重试" in text and "会员登录方式不受影响" in text and "损坏" not in text, text
        still_works(owner)
        conn.execute("ROLLBACK")
    assert [c["name"] for c in saved(owner)] == ["我的 OpenAI"] and len(events(dbp, *KINDS)) == 1


def test_unreadable_secret_is_shown_and_can_be_replaced(owner, nexus_data, cipher, monkeypatch):
    made, fake = make(owner), api._dpapi
    monkeypatch.setattr(api, "_dpapi", lambda name, data: fail() if name == "CryptUnprotectData" else fake(name, data))  # 换了 Windows 账号
    [one] = saved(owner)
    assert "解不开" in one["problem"] and "会员登录方式不受影响" in one["problem"] and one["last4"] == "WXYZ"
    with pytest.raises(nx.NexusError, match="「我的 OpenAI」：这个密钥现在解不开"):
        api.Store(nexus_data).reveal(made)
    assert owner.post(f"/api/connections/{made}/edit", json={**CODEX, "daily_usd": 1}).json()["connections"][0]["daily_usd"] == 1
    monkeypatch.setattr(api, "_dpapi", fake)
    with closing(sqlite3.connect(nexus_data / "api" / "api.db")) as conn, conn:
        conn.execute("UPDATE connections SET secret='文字'")
    assert "解不开" in saved(owner)[0]["problem"]
    assert owner.post(f"/api/connections/{made}/key", json={"key": OTHER}).json()["connections"][0]["problem"] == ""
    assert api.Store(nexus_data).reveal(made) == OTHER


def test_reading_creates_nothing(owner, nexus_data):
    assert saved(owner) == [] and not (nexus_data / "api").exists()


def test_line_budget():
    """CONFIRMED.md「英文界面」（2026-12-30）：nexus/api.py 不超过 360 行。"""
    assert len(Path(api.__file__).read_text(encoding="utf-8").splitlines()) <= 360
