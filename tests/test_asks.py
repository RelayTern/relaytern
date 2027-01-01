"""T-136（nexus/asks.py）：专用密钥合并任务的每个条件、代做人工验收，以及「等你确认」的记录。仓库和任务目录都在 tmp_path 里。"""

import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from nexus import asks, auth, commit, config, integrity, merge, push, reply, sync, web
from nexus import db as nx
from nexus.auto import checks

from .conftest import board, commit_all, git
from .test_auto_sync import advance  # 只提交指定的文件：看板启动时生成的 .nexus/chat.toml 不带进去
from .test_keys import bearer, browser, events, make_key
from .test_merge import MSG, changes, head, review, task
from .test_sync import OTHER, g, main, snapshot, start  # noqa: F401
from .test_sync_board import client, passed  # noqa: F401

NOTE = "打开看板试了推送和忽略，都正常。"
RULE = {"SPEC.md": "规则改了\n"}


@pytest.fixture
def key(client, dbp):  # noqa: F811
    secret = make_key(client.app)[1]
    with nx._tx(dbp) as conn:
        conn.execute("DELETE FROM events")  # 「生成密钥」这一条：start 从模板复制记录，编号从 1 开始，会重复
    return bearer(client.app, secret)


def merge_it(c, action="commit", **body):
    return c.post(f"/api/tasks/1/{action}", json=body)


def lacks(r, *names: str) -> None:
    assert r.status_code == 403 and r.json()["missing"] == list(names) and "什么都没做" in r.json()["error"], r.text
    assert all(f"· {name}" in r.json()["error"] for name in names)


def listed(c) -> list[tuple]:
    return [(a["via"], a["name"], a["task"], a["missing"]) for a in c.get("/api/state").json()["asks"]]


def set_spec(dbp, spec: str) -> None:
    with nx._tx(dbp) as conn:
        conn.execute("UPDATE tasks SET spec=? WHERE id=1", (spec,))


# ---------- 合并：条件都满足 ----------


@pytest.mark.parametrize("action", ["commit", "done"])
def test_key_merges_when_nothing_is_missing(main, dbp, start, client, key, action):  # noqa: F811
    path = start()
    if action == "done":
        commit_all(path, MSG)
    passed(dbp)
    r = merge_it(key, action, message="密钥自己写的说明")
    assert r.status_code == 200, r.text
    assert task(dbp)["status"] == "done" and not path.exists() and changes(main) == ""
    assert git(main, "log", "-2", "--format=%s", "--topo-order").splitlines() == ["merge: 加功能 (T-001)", MSG]  # 只用自动生成的说明
    done = events(dbp, "done")[-1]
    assert (done["actor"], done["via"], done["detail"]) == ("human", "Jarvis", "已核对")
    assert listed(client) == [] and not events(dbp, "accept")
    again = merge_it(key, action)
    assert again.status_code == 400 and "已经完成" in again.json()["error"] and listed(client) == []  # 没有要本人做的事，不记


@pytest.mark.parametrize("action", ["commit", "done"])
def test_key_merges_a_task_without_its_own_dir(main, g, dbp, client, key, action):  # noqa: F811
    nx.create_task(dbp, "加功能", "规格")
    review(dbp, g, main)
    lacks(merge_it(key, action), "没有全量测试通过的结果", *["内容还没有提交"] * (action == "done"))
    passed(dbp)
    if action == "done":
        git(main, "add", "app.py", "new.txt")
        git(main, "commit", "-q", "--no-verify", "-m", MSG)
    assert merge_it(key, action).status_code == 200 and events(dbp, "done")[-1]["via"] == "Jarvis"
    assert git(main, "log", "-1", "--format=%s").strip() == MSG and not nx.task_detail(dbp, 1)["task"]["has_wip"]


# ---------- 合并：缺一条就拒绝 ----------


def test_not_waiting_for_confirmation(dbp, start, client, key):  # noqa: F811
    start()
    passed(dbp)
    nx.reject(dbp, 1, "再改改")
    for action in ("commit", "done"):
        lacks(merge_it(key, action), "不是待人工确认")
    assert task(dbp)["status"] == "todo" and listed(client) == [("Jarvis", "提交并完成", "T-001", "不是待人工确认"), ("Jarvis", "完成", "T-001", "不是待人工确认")]


def test_content_differs_from_the_review(main, dbp, start, client, key):  # noqa: F811
    path = start()
    passed(dbp)  # 测试结果仍然对应评审的那份清单，只有内容变了
    (path / "app.py").write_text("print('没评审过')\n", encoding="utf-8")
    before = snapshot(main, path, dbp)
    r = merge_it(key)
    lacks(r, asks.DIFFERENT)
    assert "app.py" in r.json()["error"] and before == snapshot(main, path, dbp)
    commit_all(path, "没评审过的也提交了")
    for action in ("commit", "done"):
        lacks(merge_it(key, action), asks.DIFFERENT)
    nx.set_task_git(dbp, 1, head(path))  # 本人点过「仍然完成」、但没有合并成：密钥不能接着用
    for action in ("commit", "done"):
        lacks(merge_it(key, action), asks.DIFFERENT)
    assert task(dbp)["status"] == "approve" and "app.py" not in client.get("/api/state").json()["asks"][0]["missing"]  # 只记固定的条件名


def test_full_tests_must_have_passed_for_this_manifest(dbp, start, client, key, monkeypatch):  # noqa: F811
    start()
    lacks(merge_it(key), "没有全量测试通过的结果")
    passed(dbp, ["python", "-m", "pytest", "-m", "not slow"])  # 跑的不是已提交的命令
    lacks(merge_it(key), "没有全量测试通过的结果")
    passed(dbp)
    file = checks.DIRS[checks.shared._key(dbp)] / "T-001" / checks.FILE
    good = checks.shared._read(file)
    for bad in ({"state": "fail"}, {"manifest": "别的清单"}):
        checks.shared._write(file, {**good, **bad})
        lacks(merge_it(key), "没有全量测试通过的结果")
    checks.shared._write(file, good)
    both = SimpleNamespace(command=("python", "-m", "pytest"), sandbox=True, read=(), outside=("python", "-m", "pytest", "-m", "host"))
    monkeypatch.setattr(checks, "_config", lambda *args: both)  # 配置了 outside：只有沙箱里那组的结果不算
    checks.shared._write(file, {**good, "sandbox": True, "read": [], "outside": []})
    lacks(merge_it(key), "没有全量测试通过的结果")
    checks.shared._write(file, {**good, "sandbox": True, "read": [], "outside": list(both.outside)})
    assert merge_it(key).status_code == 200


def test_ticks_and_force_belong_to_the_owner(dbp, start, client, key):  # noqa: F811
    path = start()
    passed(dbp)
    for value in (True, "true", 1):
        lacks(merge_it(key, tests_confirmed=value), asks.TICK)
    commit_all(path, MSG)
    lacks(merge_it(key, "done", force=True), "强行完成只有本人能做")
    lacks(merge_it(key, "done", force=True, tests_confirmed=True), "强行完成只有本人能做", asks.TICK)
    assert task(dbp)["status"] == "approve"


@pytest.mark.parametrize("files, why", [(OTHER, "要先同步目标分支"), (RULE, asks.CHOICE)], ids=["sync", "choice"])
def test_target_branch_moved(main, dbp, start, client, key, files, why):  # noqa: F811
    path = start()
    passed(dbp)
    to = advance(main, files)
    before = snapshot(main, path, dbp)
    lacks(merge_it(key), why)
    assert head(main) == to and before == snapshot(main, path, dbp)
    (main / "mine.txt").write_text("我的", encoding="utf-8")
    lacks(merge_it(key), why, "现在不能合并")


def test_cannot_commit_or_merge_now(main, dbp, start, client, key):  # noqa: F811
    path = start()
    passed(dbp)
    lacks(merge_it(key, "done"), "内容还没有提交")
    (main / "mine.txt").write_text("我的", encoding="utf-8")
    r = merge_it(key)
    lacks(r, "现在不能合并")
    assert "mine.txt" in r.json()["error"] and git(path, "status", "--porcelain") != ""  # 不会先提交、以后再合并
    (main / "mine.txt").unlink()
    git(path, "add", "app.py")
    lacks(merge_it(key), "现在不能提交")
    git(path, "reset", "-q")
    monkey = path.with_name("moved")
    path.rename(monkey)
    lacks(merge_it(key), "查不了能不能合并")  # 任务目录不见了
    monkey.rename(path)
    assert merge_it(key).status_code == 200


def test_everything_missing_is_listed_at_once(main, dbp, start, client, key):  # noqa: F811
    path = start()
    set_spec(dbp, "规格\n人工验收（由人检查，评审不判）：看一眼")
    (path / "app.py").write_text("print('没评审过')\n", encoding="utf-8")
    (main / "mine.txt").write_text("我的", encoding="utf-8")
    names = [asks.TICK, asks.DIFFERENT, "没有全量测试通过的结果", "现在不能合并", "没有「代做人工验收」授权", "没有填写验收说明"]
    lacks(merge_it(key, tests_confirmed=True), *names)
    assert listed(client) == [("Jarvis", "提交并完成", "T-001", "；".join(names))]


def test_mismatch_found_after_commit_is_refused_and_recorded(dbp, start, client, key, monkeypatch):  # noqa: F811
    start()
    passed(dbp)

    def late(*args, **kw):  # 提交钩子改了内容：提交以后核对才看出来
        raise integrity.Mismatch("T-001 任务分支上的提交和评审通过时不一致（1 处）", [{"path": "a", "reason": "b"}])

    monkeypatch.setattr(merge, "commit_done", late)
    r = merge_it(key)
    assert r.status_code == 403 and r.json()["missing"] == [asks.DIFFERENT] and listed(client) == [("Jarvis", "提交并完成", "T-001", asks.DIFFERENT)]


def test_not_while_tests_are_running(dbp, start, client, key):  # noqa: F811
    start()
    passed(dbp)
    client.app.state.auto.running = {"task": "T-001", "agent": "nexus", "role": checks.ROLE}
    for action in ("commit", "done"):
        r = merge_it(key, action)
        assert r.status_code == 400 and "正在运行全量测试" in r.json()["error"]
    client.app.state.auto.running = None
    assert listed(client) == [] and merge_it(key).status_code == 200


# ---------- 人工验收 ----------


@pytest.mark.parametrize("action", ["commit", "done"])
def test_acceptance_needs_a_grant_and_a_note(main, dbp, start, client, action):  # noqa: F811
    path = start()
    set_spec(dbp, "## 验收标准\n- 通过\n人工验收（由人检查，评审不判）：看一眼页面")
    if action == "done":
        commit_all(path, MSG)
    passed(dbp)
    key_id, secret = make_key(client.app)
    key = bearer(client.app, secret)
    lacks(merge_it(key, action, acceptance=NOTE), "没有「代做人工验收」授权")
    lacks(merge_it(key, action), "没有「代做人工验收」授权", "没有填写验收说明")
    client.app.state.auth.change_key(key_id, "accept", True)
    for bad in (None, "", " " * 20, "看过了都正常" + " " * 10, "长" * 1001, 12345678901, ["看过了，都正常，没有问题。"]):
        lacks(merge_it(key, action, acceptance=bad), "没有填写验收说明")
    assert task(dbp)["status"] == "approve" and not events(dbp, "accept")
    r = merge_it(key, action, acceptance=f"  {NOTE}\n第二行 ")
    assert r.status_code == 200, r.text
    told = client.get("/api/tasks/T-001").json()["events"][-2:]  # 任务历史：先是验收说明，再是完成，都写着是谁代做的
    assert [(e["action"], e["actor"], e["via"], e["detail"]) for e in told] == [("accept", "human", "Jarvis", f"{NOTE}\n第二行"), ("done", "human", "Jarvis", "已核对")]
    seen = client.get("/api/security/overview").json()["events"]
    assert ("accept", "Jarvis", "T-001") in [(e["type"], e["via"], e["task"]) for e in seen]


@pytest.mark.parametrize("action", ["commit", "done"])
@pytest.mark.parametrize("spec", ["## Acceptance\n- passes\nManual check: look at the page", "Acceptance: passes\n" + reply.WORDS["en"]["manual"] + "look at it",
                                  "manual\u00a0CHECK by the owner"], ids=["field", "imported", "case"])
def test_manual_check_needs_the_same_grant_and_note(main, dbp, start, client, action, spec):  # noqa: F811
    """T-153：规格用英文写的 Manual check 和「人工验收」一样要授权和验收说明。"""
    path = start()
    set_spec(dbp, spec)
    if action == "done":
        commit_all(path, MSG)
    passed(dbp)
    key_id, secret = make_key(client.app)
    key = bearer(client.app, secret)
    lacks(merge_it(key, action, acceptance=NOTE), "没有「代做人工验收」授权")
    lacks(merge_it(key, action), "没有「代做人工验收」授权", "没有填写验收说明")
    client.app.state.auth.change_key(key_id, "accept", True)
    lacks(merge_it(key, action), "没有填写验收说明")
    assert task(dbp)["status"] == "approve" and not events(dbp, "accept")
    assert merge_it(key, action, acceptance=NOTE).status_code == 200
    assert [e["detail"] for e in events(dbp, "accept")] == [NOTE] and task(dbp)["status"] == "done"


def test_words_that_only_look_alike_do_not_count(dbp, start, client):  # noqa: F811
    start()
    set_spec(dbp, "Read the manual, then check the page. The manual checklist is separate from manually checking.")
    passed(dbp)
    r = merge_it(bearer(client.app, make_key(client.app)[1]))
    assert r.status_code == 403 and "人工验收" in r.json()["error"]  # manual checklist 里也有 manual check：宁可多问一次
    set_spec(dbp, "Read the manual, then check the page.")
    assert merge_it(bearer(client.app, make_key(client.app, "Friday")[1])).status_code == 200 and not events(dbp, "accept")


def test_note_length_limits(dbp, start, client):  # noqa: F811
    start()
    token = nx.VIA.set(nx.Who(1, "Jarvis", ("accept",)))
    try:
        for note, ok in (("九" * 9, False), ("十" * 10, True), ("千" * 1000, True), ("千" * 1001, False)):
            missing, kept = asks.lacking(dbp, None, {"status": "todo", "spec": "人工验收：看"}, "commit", SimpleNamespace(acceptance=note))
            assert (len(missing) == 1) == ok and kept == note
        assert asks.lacking(dbp, None, {"status": "todo", "spec": "没有"}, "commit", SimpleNamespace(acceptance=NOTE))[1] is None  # 规格不要求的不记
    finally:
        nx.VIA.reset(token)


def test_failed_merge_leaves_no_acceptance(main, dbp, start, client, monkeypatch):  # noqa: F811
    start()
    set_spec(dbp, "人工验收：看")
    passed(dbp)
    key = bearer(client.app, make_key(client.app, "Jarvis", "accept")[1])
    monkeypatch.setattr(merge, "_merge", lambda *args: (_ for _ in ()).throw(nx.NexusError("合并时出错")))
    assert merge_it(key, acceptance=NOTE).status_code == 400
    assert task(dbp)["status"] == "approve" and not events(dbp, "accept")


# ---------- 本人的合并流程不变 ----------


def test_owner_merges_exactly_as_before(main, dbp, start, client, monkeypatch):  # noqa: F811
    path = start()
    set_spec(dbp, "人工验收：看")
    monkeypatch.setattr(asks, "by_key", None)
    monkeypatch.setattr(asks, "lacking", None)
    r = merge_it(client, message="feat: 本人写的")
    assert r.status_code == 400 and "我已跑过全量测试" in r.json()["error"] and set(r.json()) == {"error"}
    (main / "mine.txt").write_text("我的", encoding="utf-8")
    r = merge_it(client, message="feat: 本人写的", tests_confirmed=True)  # 照旧先提交到任务分支，处理好以后再点一次
    assert r.status_code == 400 and "再点一次「提交并完成」" in r.json()["error"] and git(path, "status", "--porcelain") == ""
    (main / "mine.txt").unlink()
    assert listed(client) == []
    r = merge_it(client, message="feat: 本人写的", tests_confirmed=True)
    assert r.status_code == 200 and set(r.json()) == {"task", "commit", "merge", "clean"}
    assert git(main, "log", "-1", "--format=%s", "main^2").strip() == "feat: 本人写的"
    assert [(e["action"], e["via"]) for e in events(dbp)][-1] == ("done", None) and not events(dbp, "accept")


def test_owner_can_still_force(dbp, start, client):  # noqa: F811
    path = start()
    (path / "app.py").write_text("print('改了')\n", encoding="utf-8")
    commit_all(path, "人改过")
    r = merge_it(client, "done", tests_confirmed=True)
    assert r.status_code == 409 and r.json()["mismatch"]
    assert merge_it(client, "done", force=True, tests_confirmed=True).status_code == 200
    assert events(dbp, "done_unverified")[-1]["via"] is None


# ---------- 等你确认 ----------


def test_every_action_a_key_may_be_refused_has_a_name():
    entries = lambda text: {e if ":" in e else f"POST:{e}" for e in text.split()}  # noqa: E731
    need = set().union(*(entries(text) for kind, text in auth.TABLE.items() if kind != auth.ALLOW)) - {"POST:/api/asks/*/dismiss"}
    have = set().union(*(entries(text) for _, text in asks.ACTIONS.values()))
    assert have - need == {"POST:/api/tasks/*/commit", "POST:/api/tasks/*/done", "POST:/api/tasks/*/sync"} and need <= have
    assert asks.find("DELETE", "/api/chat/groups") == ("sessions", "") and asks.find("POST", "/api/chat/groups") is None
    assert asks.find("POST", "/api/tasks/T-007/clean") == ("clean", "T-007") and asks.find("POST", "/api/agents/codex") == ("limits", "")


def test_refused_requests_are_recorded_without_their_content(dbp, client, key):  # noqa: F811
    secret = "不该留下的内容"
    assert key.post("/api/push", json={"target": secret}).status_code == 403
    assert key.post("/api/agents/codex", json={"memo": secret}).status_code == 403
    assert key.post("/api/auth/keys", json={"name": secret}).status_code == 403
    assert key.request("DELETE", f"/api/chat/groups?group={secret}").status_code == 403
    assert listed(client) == [("Jarvis", "推送", None, "没有「推送」授权"), ("Jarvis", "改额度和限流", None, "没有「改额度和限流」授权"),
                              ("Jarvis", "管理专用密钥", None, "只有本人能做"), ("Jarvis", "删除会话", None, "没有「删除会话」授权")]
    assert [set(a) for a in client.get("/api/state").json()["asks"]][0] == {"id", "via", "action", "name", "task", "missing", "at"}
    with nx._read(dbp) as conn:
        assert secret not in str([tuple(r) for r in conn.execute("SELECT * FROM asks")])
    browser(client.app, make_key(client.app, "另一个")[1]).post("/api/push", json={})  # 用密钥登录的浏览器也一样
    assert listed(client)[-1][:2] == ("另一个", "推送")


def test_not_recorded(dbp, client, key):  # noqa: F811
    nx.create_task(dbp, "任务", "规格")
    for path in ("/api/tasks/99/clean", "/api/tasks/x/clean", "/api/tasks/²/clean", f"/api/tasks/{'9' * 30}/clean", "/api/asks/1/dismiss", "/no-such"):
        assert key.post(path, json={}).status_code == 403, path  # 没有这个任务、没有这个接口、「忽略」
    assert key.get("/api/state").status_code == 200 and key.post("/api/tasks/1/block", json={"reason": "x"}).status_code == 200
    assert client.post("/api/tasks/1/commit", json={"message": "m"}).status_code == 400  # 本人自己没做成的
    assert bearer(client.app, "nxk_" + "0" * 43).post("/api/push", json={}).status_code == 401
    with nx._read(dbp) as conn:
        assert conn.execute("SELECT count(*) FROM asks").fetchone()[0] == 0


def test_same_request_is_kept_once(dbp, client, key, monkeypatch):  # noqa: F811
    nx.create_task(dbp, "任务", "规格")
    monkeypatch.setattr(nx, "now", lambda: "2026-12-29T01:00:00+00:00")
    for _ in range(3):
        key.post("/api/push", json={})
        merge_it(key)
    [first, second] = client.get("/api/state").json()["asks"]
    monkeypatch.setattr(nx, "now", lambda: "2026-12-29T02:00:00+00:00")
    merge_it(key, tests_confirmed=True)
    again = client.get("/api/state").json()["asks"]
    assert again == [first, {**second, "at": "2026-12-29T02:00:00+00:00", "missing": f"{asks.TICK}；不是待人工确认"}]  # 换成最近一次的时间和条件
    merge_it(key, "done")
    assert len(listed(client)) == 3  # 不同的动作另算


def test_at_most_twenty_the_oldest_goes_first(dbp, client, key):  # noqa: F811
    for i in range(1, 26):
        nx.create_task(dbp, f"任务{i}", "规格")
        assert key.post(f"/api/tasks/{i}/commit", json={}).status_code == 403
    assert [a[2] for a in listed(client)] == [f"T-{i:03d}" for i in range(6, 26)]
    with nx._read(dbp) as conn:
        assert conn.execute("SELECT count(*) FROM asks").fetchone()[0] == asks.KEEP == 20


def test_kept_after_the_board_restarts(main, dbp, client, key):  # noqa: F811
    key.post("/api/push", json={})
    before = client.get("/api/state").json()["asks"]
    nx.init_db(dbp)
    again = web.create_app(config.Config(project=main, db=dbp, agent=None, stale_min=45, web_port=8765))
    try:
        assert len(before) == 1 and board(again).get("/api/state").json()["asks"] == before
    finally:
        again.state.auto.close()
        again.state.chat.shutdown()


def test_gone_once_the_owner_did_it_or_the_task_changed(dbp, start, client, key, monkeypatch):  # noqa: F811
    start()
    merge_it(key)
    key.post("/api/push", json={})
    key.post("/api/auto/parallel", json={"on": True})
    assert [a[1] for a in listed(client)] == ["提交并完成", "推送", "改并行开关"]
    results = [nx.NexusError("没有推送成"), {"pushed": 1}]
    monkeypatch.setattr(push, "push", lambda *args: (_ for _ in ()).throw(r) if isinstance(r := results.pop(0), Exception) else r)
    assert client.post("/api/push", json={}).status_code == 400 and len(listed(client)) == 3  # 没做成的不算
    assert client.post("/api/push", json={}).status_code == 200
    assert [a[1] for a in listed(client)] == ["提交并完成", "改并行开关"]
    assert merge_it(client, message=MSG, tests_confirmed=True).status_code == 200  # 本人完成了任务
    assert [a[1] for a in listed(client)] == ["改并行开关"]


def test_task_going_back_and_forth_does_not_revive_the_request(g, dbp, start, client, key):  # noqa: F811
    path = start()
    merge_it(key)
    assert len(listed(client)) == 1
    assert client.post("/api/tasks/1/reject", json={"reason": "再改改"}).status_code == 200 and listed(client) == []
    review(dbp, g, path, lambda where: (where / "app.py").write_text("print('第二版')\n", encoding="utf-8"))
    assert task(dbp)["status"] == "approve" and listed(client) == []  # 又到了待人工确认，是另一件事
    merge_it(key)
    assert len(listed(client)) == 1
    with nx._read(dbp) as conn:
        assert conn.execute("SELECT count(*) FROM asks").fetchone()[0] == 1  # 失效的在下次写入时去掉


def test_clean_request_goes_away_with_the_task_dir(dbp, start, client, key, monkeypatch):  # noqa: F811
    start()
    key.post("/api/tasks/1/clean", json={})
    assert listed(client) == []  # 还没完成，没有要清理的
    with monkeypatch.context() as m:
        m.setattr(merge.worktree, "clean_task", lambda *args: (_ for _ in ()).throw(nx.NexusError("被占用")))
        assert merge_it(client, message=MSG, tests_confirmed=True).json()["clean"]["status"] == "待清理"
        key.post("/api/tasks/1/clean", json={})
        assert listed(client) == [("Jarvis", "清理任务目录", "T-001", "只有本人能做")]
        assert client.post("/api/tasks/1/clean").json()["status"] == "待清理" and len(listed(client)) == 1
    assert client.post("/api/tasks/1/clean").json()["status"] == "已清理" and listed(client) == []


def test_only_the_owner_can_dismiss(dbp, client, key):  # noqa: F811
    key.post("/api/push", json={})
    key.post("/api/auto/parallel", json={"on": True})
    first, second = client.get("/api/state").json()["asks"]
    assert key.post(f"/api/asks/{first['id']}/dismiss").status_code == 403 and len(listed(client)) == 2
    assert client.post(f"/api/asks/{first['id']}/dismiss").json() == {"asks": [second]}
    assert client.post(f"/api/asks/{first['id']}/dismiss").status_code == 200  # 已经没有的也算成功
    key.post("/api/push", json={})  # 忽略以后又来：重新列出，编号是新的，桌面通知会再提醒
    assert client.get("/api/state").json()["asks"][-1]["id"] > second["id"]


def test_sync_that_needs_a_person_is_recorded(dbp, client, key):  # noqa: F811
    nx.create_task(dbp, "任务", "规格")
    r = key.post("/api/tasks/1/sync", json={"choice": "x", "tests_confirmed": True})
    assert r.status_code == 403 and r.json()["missing"] == [asks.CHOICE, asks.TICK]
    assert listed(client) == [("Jarvis", "同步目标分支", "T-001", f"{asks.CHOICE}；{asks.TICK}")]


def test_request_is_answered_even_if_it_cannot_be_recorded(dbp, client, key, capfd):  # noqa: F811
    with closing(sqlite3.connect(dbp)) as conn, conn:
        conn.execute("DROP TABLE asks")
    r = key.post("/api/push", json={})
    assert r.status_code == 403 and "需要本人授权" in r.json()["error"] and "没有记下「等你确认」（推送）" in capfd.readouterr().err


# ---------- 请本人处理（T-139） ----------


def ask(c, action, task=None, **more):
    return c.post("/api/asks", json={"action": action, "task": task, **more})


def rows(dbp) -> list[tuple]:
    with nx._read(dbp) as conn:
        return [tuple(r) for r in conn.execute("SELECT via, action, task_id FROM asks ORDER BY id")]


@pytest.fixture
def frozen(monkeypatch):
    """做事的函数都换成一调用就失败的。"""
    def never(*args, **kw):
        raise AssertionError("不应该执行")

    for where, names in ((merge, ("commit_done", "done", "clean", "_merge")), (sync, ("sync", "request")), (commit, ("commit", "write")), (push, ("push",)),
                         (nx, ("mark_done", "set_agent_limit")), (auth.Auth, ("create_key", "change_key", "logout_all"))):
        for name in names:
            monkeypatch.setattr(where, name, never)


WHOLE = {"push": "没有「推送」授权", "project": "没有「新建项目」授权", "limits": "没有「改额度和限流」授权", "parallel": "没有「改并行开关」授权", "restart": "没有「重启和关闭看板」授权",
         "stop": "没有「重启和关闭看板」授权", "sessions": "没有「删除会话」授权", "records": "没有「清空自动流转记录」授权", "keys": "只有本人能做", "logout": "只有本人能做",
         "api": "只有本人能做", "attach": "没有「新建项目」授权", "workroot": "只有本人能做", "language": "只有本人能做"}


@pytest.mark.parametrize("action", WHOLE)
def test_request_leaves_one_and_does_nothing(dbp, client, key, frozen, action):  # noqa: F811
    before = events(dbp)
    for _ in range(3):  # 重复点只留一条
        r = ask(key, action)
        assert r.status_code == 200, r.text
    [one] = r.json()["asks"]
    assert (one["via"], one["action"], one["name"], one["task"], one["missing"]) == ("Jarvis", action, asks.ACTIONS[action][0], None, WHOLE[action])
    assert client.get("/api/state").json()["asks"] == r.json()["asks"] and rows(dbp) == [("Jarvis", action, 0)]
    assert events(dbp) == before  # 没有执行，也没有用掉授权的记录


def test_every_action_can_be_requested():
    assert set(WHOLE) | {"commit", "done", "sync", "clean"} == set(asks.ACTIONS)


@pytest.mark.parametrize("action", ["commit", "done"])
def test_request_does_not_merge_even_when_nothing_is_missing(main, dbp, start, client, key, action):  # noqa: F811
    path = start()
    if action == "done":
        commit_all(path, MSG)
    passed(dbp)
    before = snapshot(main, path, dbp)
    for _ in range(2):
        r = ask(key, action, "T-001", message="说明", force=True, acceptance=NOTE)  # 多写的一律不看
        assert r.status_code == 200, r.text
    assert listed(client) == [("Jarvis", asks.ACTIONS[action][0], "T-001", asks.REQUEST)]
    assert before == snapshot(main, path, dbp) and task(dbp)["status"] == "approve" and not events(dbp, "done", "accept")
    assert merge_it(key, action).status_code == 200 and listed(client) == []  # 条件确实都满足：真的去做就能合并


def test_request_to_merge_says_what_is_missing(main, dbp, start, client, key, frozen):  # noqa: F811
    path = start()
    set_spec(dbp, "人工验收：看一眼")
    advance(main, RULE)
    status = git(path, "status", "--porcelain")
    assert ask(key, "commit", "T-001").status_code == 200
    [one] = client.get("/api/state").json()["asks"]
    assert one["missing"].split("；") == ["没有全量测试通过的结果", asks.CHOICE, "没有「代做人工验收」授权"]  # 验收说明是代做时才要写的
    assert ask(key, "sync", "1").status_code == 200
    assert listed(client)[1] == ("Jarvis", "同步目标分支", "T-001", f"没有全量测试通过的结果；{asks.CHOICE}")
    assert task(dbp)["status"] == "approve" and git(path, "status", "--porcelain") == status


def test_request_to_clean_needs_a_dir_left_behind(dbp, start, client, key, monkeypatch):  # noqa: F811
    path = start()
    assert ask(key, "clean", "T-001").status_code == 400 and rows(dbp) == []  # 还没完成
    with monkeypatch.context() as m:
        m.setattr(merge.worktree, "clean_task", lambda *args: (_ for _ in ()).throw(nx.NexusError("被占用")))
        assert merge_it(client, message=MSG, tests_confirmed=True).json()["clean"]["status"] == "待清理"
    for _ in range(2):
        assert ask(key, "clean", "T-001").status_code == 200
    assert listed(client) == [("Jarvis", "清理任务目录", "T-001", "只有本人能做")] and path.exists()
    assert client.post("/api/tasks/1/clean").json()["status"] == "已清理" and listed(client) == []
    assert ask(key, "clean", "T-001").status_code == 400


def test_request_refuses_wrong_names_and_tasks(dbp, start, client, key):  # noqa: F811
    start()
    nx.create_task(dbp, "还没开始", "规格")
    for action in (None, "", "nope", "accept", "POST", "提交并完成", "/api/push", 1, True, ["push"], {"a": 1}):
        assert ask(key, action).status_code == 400, action
    for bad in (None, "", "x", "0", "T-000", "99", "T-099", "²", "9" * 30, "-1", "1/../2", " 1", "T-001\n", True, ["T-001"], {"id": 1}):
        for action in ("commit", "done", "sync", "clean"):
            assert ask(key, action, bad).status_code == 400, (action, bad)
    for bad in ("T-001", "", 0):
        assert ask(key, "push", bad).status_code == 400, bad  # 不属于任务的，不收任务号
    for action in ("commit", "done", "sync", "clean"):
        assert ask(key, action, "T-002").status_code == 400, action  # 不是待人工确认，没有要做的
    assert key.post("/api/asks").status_code == 400
    for body in ("[]", "push", '"push"', "{"):
        assert key.post("/api/asks", content=body, headers={"Content-Type": "application/json"}).status_code in (400, 422), body
    assert rows(dbp) == []


def test_owner_cannot_request(dbp, start, client, frozen):  # noqa: F811
    start()
    for action, target in (("push", None), ("commit", "T-001"), ("nope", None)):
        r = ask(client, action, target)
        assert r.status_code == 400 and "本人请直接操作" in r.json()["error"]
    assert rows(dbp) == []


def test_requests_are_kept_per_key_and_do_not_need_a_missing_grant(dbp, client, key):  # noqa: F811
    other = browser(client.app, make_key(client.app, "另一个", "push")[1])  # 有授权的也可以请本人做，例如仓库不是私有的
    assert ask(key, "push").status_code == ask(other, "push").status_code == 200
    assert listed(client) == [("Jarvis", "推送", None, "没有「推送」授权"), ("另一个", "推送", None, asks.REQUEST)]
    first = client.get("/api/state").json()["asks"][0]
    assert ask(key, "push").json()["asks"][0]["id"] == first["id"]  # 编号不变，桌面通知不会再提醒一次


def test_line_budget():
    """CONFIRMED.md「安装和首次使用向导」（2026-12-29）：nexus/asks.py 不超过 250 行。"""
    with open(asks.__file__, encoding="utf-8") as f:
        assert len(f.readlines()) <= 250
