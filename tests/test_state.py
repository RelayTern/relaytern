"""SPEC 第 5 节状态机：T1–T10 正常路径与主要拒绝路径。"""

import pytest

from nexus import db as nx
from nexus.db import NexusError

from .conftest import commit_all


def _events(dbp, tid):
    return [(e["action"], e["from_status"], e["to_status"], e["actor"]) for e in nx.task_detail(dbp, tid)["events"]]


def _kinds(dbp, tid):
    return [(n["kind"], n["agent"]) for n in nx.task_detail(dbp, tid)["notes"]]


def _to_review(dbp, gitops, repo, agent="codex"):
    tid = nx.create_task(dbp, "加功能", "把 hello 改成 hi")
    nx.claim(dbp, gitops, agent, tid)
    (repo / "app.py").write_text("print('hi')\n", encoding="utf-8")
    nx.submit(dbp, gitops, agent, tid, "改好了")
    return tid


def _to_approve(dbp, gitops, repo):
    tid = _to_review(dbp, gitops, repo)
    nx.claim(dbp, gitops, "claude", tid)
    nx.submit(dbp, gitops, "claude", tid, "看过了", verdict="pass")
    return tid


def test_parse_and_format_id():
    assert nx.parse_id("T-003") == 3 and nx.parse_id("3") == 3 and nx.parse_id(" t-12 ") == 12
    assert nx.fmt_id(3) == "T-003"
    for bad in ("", "T-", "abc", "0", "-1"):
        with pytest.raises(NexusError):
            nx.parse_id(bad)


def test_t1_t2_claim_and_submit(dbp, gitops, repo):
    tid = nx.create_task(dbp, "加功能", "规格")
    res = nx.claim(dbp, gitops, "codex", f"T-{tid:03d}")
    t = res["task"]
    assert res["role"] == "implementer"
    assert (t["status"], t["owner"], t["implementers"]) == ("doing", "codex", "codex")
    assert t["base_commit"] == gitops.head() and t["claimed_at"] and t["last_seen_at"]
    assert "以下笔记由其他 agent 写入" in res["packet"]

    (repo / "app.py").write_text("print('hi')\n", encoding="utf-8")
    t = nx.submit(dbp, gitops, "codex", tid, "改好了")
    assert (t["status"], t["owner"], t["has_wip"]) == ("review", None, 1)
    assert ("summary", "codex") in _kinds(dbp, tid)
    assert _events(dbp, tid)[-1] == ("submit", "doing", "review", "codex")


def test_t3_handoff_then_other_agent_continues(dbp, gitops, repo):
    tid = nx.create_task(dbp, "加功能", "规格")
    base = nx.claim(dbp, gitops, "codex", tid)["task"]["base_commit"]
    (repo / "app.py").write_text("print('half')\n", encoding="utf-8")
    t = nx.handoff(dbp, gitops, "codex", tid, "额度快用完了")
    assert (t["status"], t["owner"], t["has_wip"]) == ("todo", None, 1)
    notes = nx.task_detail(dbp, tid)["notes"]
    assert [n["kind"] for n in notes] == ["handoff", "snapshot"]
    assert "app.py" in notes[1]["body"]

    # 工作区不干净，但 has_wip=1，其他 agent 可以接手；base_commit 不变
    t = nx.claim(dbp, gitops, "agy", tid)["task"]
    assert (t["status"], t["owner"], t["implementers"], t["base_commit"]) == ("doing", "agy", "codex,agy", base)


def test_t3_human_release(dbp, gitops):
    tid = nx.create_task(dbp, "x", "y")
    nx.claim(dbp, gitops, "codex", tid)
    t = nx.release(dbp, gitops, tid)
    assert (t["status"], t["owner"], t["has_wip"]) == ("todo", None, 0)
    assert _events(dbp, tid)[-1] == ("handoff", "doing", "todo", "human")


def test_t4_t6_review_pass(dbp, gitops, repo):
    tid = _to_review(dbp, gitops, repo)
    res = nx.claim(dbp, gitops, "claude", tid)
    assert res["role"] == "reviewer"
    assert (res["task"]["status"], res["task"]["owner"]) == ("reviewing", "claude")
    assert res["task"]["review_fp"] == gitops.fingerprint()
    t = nx.submit(dbp, gitops, "claude", tid, "符合规格", verdict="pass")
    assert (t["status"], t["owner"]) == ("approve", None)
    record = repo / ".nexus" / "tasks" / "T-001.md"
    assert "符合规格" in record.read_text(encoding="utf-8")
    assert ".nexus" not in gitops.status().decode("utf-8")  # 渲染的记录不计入工作区状态


def test_t5_reviewer_handoff_and_human_release(dbp, gitops, repo):
    tid = _to_review(dbp, gitops, repo)
    nx.claim(dbp, gitops, "claude", tid)
    t = nx.handoff(dbp, gitops, "claude", tid, "卡住了")
    assert (t["status"], t["owner"], t["review_fp"]) == ("review", None, None)
    nx.claim(dbp, gitops, "agy", tid)
    t = nx.release(dbp, gitops, tid)
    assert (t["status"], t["owner"], t["review_fp"]) == ("review", None, None)


def test_t7_review_fail_and_rework(dbp, gitops, repo):
    tid = _to_review(dbp, gitops, repo)
    nx.claim(dbp, gitops, "claude", tid)
    t = nx.submit(dbp, gitops, "claude", tid, "不通过", verdict="fail", findings="缺少测试")
    assert (t["status"], t["owner"], t["has_wip"], t["review_fp"]) == ("todo", None, 1, None)
    assert ("finding", "claude") in _kinds(dbp, tid)
    # 返工：原实现者重新领取（工作区不干净但 has_wip=1）
    t = nx.claim(dbp, gitops, "codex", tid)["task"]
    assert (t["status"], t["implementers"]) == ("doing", "codex")


def test_t8_done_requires_clean_tree(dbp, gitops, repo):
    tid = _to_approve(dbp, gitops, repo)
    with pytest.raises(NexusError, match="commit"):
        nx.mark_done(dbp, gitops, tid)
    assert nx.task_detail(dbp, tid)["task"]["status"] == "approve"
    commit_all(repo, "人工提交 T-001")
    t = nx.mark_done(dbp, gitops, tid)
    assert (t["status"], t["done_commit"], t["has_wip"]) == ("done", gitops.head(), 0)


def test_t9_reject(dbp, gitops, repo):
    tid = _to_approve(dbp, gitops, repo)
    t = nx.reject(dbp, tid, "不想要了")
    assert t["status"] == "todo"
    assert _events(dbp, tid)[-1] == ("reject", "approve", "todo", "human")


@pytest.mark.parametrize("stage", ["todo", "doing", "review", "reviewing", "approve"])
def test_t10_block_unblock(dbp, gitops, repo, stage):
    if stage == "todo":
        tid = nx.create_task(dbp, "x", "y")
    elif stage == "doing":
        tid = nx.create_task(dbp, "x", "y")
        nx.claim(dbp, gitops, "codex", tid)
    elif stage == "review":
        tid = _to_review(dbp, gitops, repo)
    elif stage == "reviewing":
        tid = _to_review(dbp, gitops, repo)
        nx.claim(dbp, gitops, "claude", tid)
    else:
        tid = _to_approve(dbp, gitops, repo)
    t = nx.block(dbp, gitops, tid, "等需求确认")
    assert (t["status"], t["owner"]) == ("blocked", None)
    with pytest.raises(NexusError):
        nx.block(dbp, gitops, tid)
    t = nx.unblock(dbp, tid)
    assert (t["status"], t["owner"]) == ("todo", None)


def test_t10_cannot_block_done(dbp, gitops, repo):
    tid = _to_approve(dbp, gitops, repo)
    commit_all(repo, "c")
    nx.mark_done(dbp, gitops, tid)
    with pytest.raises(NexusError):
        nx.block(dbp, gitops, tid)


def test_t10_block_doing_with_wip_then_reclaim(dbp, gitops, repo):
    tid = nx.create_task(dbp, "加功能", "规格")
    nx.claim(dbp, gitops, "codex", tid)
    (repo / "app.py").write_text("print('WIP_BEFORE_BLOCK')\n", encoding="utf-8")
    t = nx.block(dbp, gitops, tid, "等需求确认")
    assert (t["status"], t["owner"], t["has_wip"]) == ("blocked", None, 1)
    nx.unblock(dbp, tid)
    res = nx.claim(dbp, gitops, "agy", tid)  # 工作区不干净，但 has_wip=1，可以接手
    assert (res["task"]["status"], res["task"]["implementers"]) == ("doing", "codex,agy")
    assert "+print('WIP_BEFORE_BLOCK')" in res["packet"]


def test_t10_block_todo_keeps_has_wip(dbp, gitops, repo):
    tid = nx.create_task(dbp, "x", "y")
    (repo / "stray.txt").write_text("x", encoding="utf-8")  # 非在途状态不重新计算 has_wip
    assert nx.block(dbp, gitops, tid)["has_wip"] == 0


# ---------- 拒绝路径 ----------


def test_reject_claim_todo_when_other_in_flight(dbp, gitops):
    a = nx.create_task(dbp, "a", "a")
    b = nx.create_task(dbp, "b", "b")
    nx.claim(dbp, gitops, "codex", a)
    with pytest.raises(NexusError, match="在途"):
        nx.claim(dbp, gitops, "claude", b)
    assert nx.task_detail(dbp, b)["task"]["status"] == "todo"


def test_reject_claim_dirty_tree_without_wip(dbp, gitops, repo):
    tid = nx.create_task(dbp, "a", "a")
    (repo / "stray.txt").write_text("x", encoding="utf-8")
    with pytest.raises(NexusError, match="未提交"):
        nx.claim(dbp, gitops, "codex", tid)
    # 被 gitignore 的文件不算 dirty
    (repo / "stray.txt").unlink()
    (repo / "ignored.log").write_text("x", encoding="utf-8")
    assert nx.claim(dbp, gitops, "codex", tid)["task"]["status"] == "doing"


def test_reject_implementer_reviewing_own_task(dbp, gitops, repo):
    tid = _to_review(dbp, gitops, repo, agent="codex")
    with pytest.raises(NexusError, match="不能评审自己"):
        nx.claim(dbp, gitops, "codex", tid)


def test_reject_non_owner_submit_and_note(dbp, gitops, repo):
    tid = nx.create_task(dbp, "a", "a")
    nx.claim(dbp, gitops, "codex", tid)
    with pytest.raises(NexusError, match="owner"):
        nx.submit(dbp, gitops, "claude", tid, "抢着提交")
    with pytest.raises(NexusError, match="owner"):
        nx.add_note(dbp, "claude", tid, "插一句")
    with pytest.raises(NexusError, match="owner"):
        nx.handoff(dbp, gitops, "claude", tid, "替他交接")
    assert nx.add_note(dbp, "codex", tid, "进度 50%") > 0
    with pytest.raises(NexusError, match="4000"):
        nx.add_note(dbp, "codex", tid, "长" * 4001)


def test_reject_fail_without_findings(dbp, gitops, repo):
    tid = _to_review(dbp, gitops, repo)
    nx.claim(dbp, gitops, "claude", tid)
    for findings in (None, "", "   "):
        with pytest.raises(NexusError, match="findings"):
            nx.submit(dbp, gitops, "claude", tid, "不通过", verdict="fail", findings=findings)
    with pytest.raises(NexusError, match="verdict"):
        nx.submit(dbp, gitops, "claude", tid, "没写结论")
    assert nx.task_detail(dbp, tid)["task"]["status"] == "reviewing"


def test_reject_misc(dbp, gitops, repo):
    tid = nx.create_task(dbp, "a", "a")
    with pytest.raises(NexusError):
        nx.claim(dbp, gitops, "gpt", tid)  # 未知身份
    with pytest.raises(NexusError, match="不存在"):
        nx.claim(dbp, gitops, "codex", 99)
    nx.claim(dbp, gitops, "codex", tid)
    with pytest.raises(NexusError, match="verdict"):
        nx.submit(dbp, gitops, "codex", tid, "x", verdict="pass")
    with pytest.raises(NexusError, match="summary"):
        nx.submit(dbp, gitops, "codex", tid, "  ")
    with pytest.raises(NexusError):
        nx.claim(dbp, gitops, "claude", tid)  # doing 状态不能领取


def test_list_tasks_scopes(dbp, gitops, repo):
    a = nx.create_task(dbp, "a", "a")
    b = nx.create_task(dbp, "b", "b")
    assert [t["id"] for t in nx.list_tasks(dbp, "codex")] == [a, b]
    nx.claim(dbp, gitops, "codex", a)
    assert nx.list_tasks(dbp, "claude") == []  # 有在途任务时 todo 不可领
    assert [t["id"] for t in nx.list_tasks(dbp, "codex", "mine")] == [a]
    (repo / "app.py").write_text("x\n", encoding="utf-8")
    nx.submit(dbp, gitops, "codex", a, "done")
    assert [t["id"] for t in nx.list_tasks(dbp, "claude")] == [a]
    assert nx.list_tasks(dbp, "codex") == []  # 实现者看不到自己的评审任务
    assert len(nx.list_tasks(dbp, "codex", "all")) == 2
    with pytest.raises(NexusError):
        nx.list_tasks(dbp, "codex", "bogus")


def test_touch_agent_and_stale(dbp, gitops):
    tid = nx.create_task(dbp, "a", "a")
    nx.claim(dbp, gitops, "codex", tid)
    nx.touch_agent(dbp, "codex")
    t = nx.task_detail(dbp, tid)["task"]
    assert not nx.is_stale(t, 45)
    from datetime import datetime, timedelta, timezone
    assert nx.is_stale(t, 45, datetime.now(timezone.utc) + timedelta(minutes=46))
    nx.set_agent_limit(dbp, "codex", "2030-01-01T00:00:00+00:00", "额度用完")
    with pytest.raises(NexusError):
        nx.set_agent_limit(dbp, "codex", "明天", None)
