"""T-137 领取码（nexus/claims.py）：谁领取的任务，只有那个会话能提交。

「会话」都是真实的 MCP 服务进程（stdio）。任务库、仓库和数据目录都在临时目录里；自动流转用 test_auto.py 的假 CLI。
"""

from __future__ import annotations

import asyncio
import json
import re
from contextlib import AsyncExitStack, closing
from datetime import datetime, timedelta, timezone

import pytest

from nexus import claims, db as nx, web
from nexus.auto import quota, restart
from nexus.config import Config
from nexus.gitops import Git

from .conftest import ROOT, board
from .test_auto import calls, fake_clis, make, project, status, to_review  # noqa: F401
from .test_auto_start import first_md, new  # noqa: F401
from .test_mcp_tools import _call, _call_err, _open
from .test_quota import out as quota_sample

OTHER = "T-001 这个任务由另一个 claude 会话持有"


def session(*steps, timeout: float = 90) -> None:
    """在一个事件循环里跑 steps（参数是 AsyncExitStack 的协程函数）。"""
    async def go():
        for step in steps:
            async with AsyncExitStack() as stack:
                await step(stack)
    asyncio.run(asyncio.wait_for(go(), timeout=timeout))


def code_in(text: str) -> str:
    [code] = claims.CODE.findall(text)
    return code


def snapshot(dbp, tid):
    """任务（不含活跃时间，每次工具调用都会更新）、笔记和事件。"""
    d = nx.task_detail(dbp, tid)
    return {k: v for k, v in d["task"].items() if k != "last_seen_at"}, d["notes"], d["events"]


async def refused(s, dbp, tid, *, reviewing=False) -> None:
    """第二个会话的五种操作都被拒绝，任务、笔记和事件都没变。"""
    before = snapshot(dbp, tid)
    verdict = {"verdict": "pass"} if reviewing else {}
    for tool, args in (("claim_task", {}), ("add_note", {"text": "插话"}), ("submit_work", {"summary": "抢着提交", **verdict}),
                       ("handoff_task", {"reason": "抢着交还"}), ("claim_task", {"path": "app.py", "page": 1})):
        err = await _call_err(s, tool, task_id="T-001", **args)
        assert OTHER in err and "释放" in err, (tool, err)
    assert snapshot(dbp, tid) == before


def test_second_session_is_refused_first_is_not_affected(repo, dbp):
    """验收 1：两个 claude 会话，实现和评审两个阶段。"""
    tid = nx.create_task(dbp, "任务", "规格")

    async def implement(stack):
        one, two = await _open(stack, "claude", repo, dbp), await _open(stack, "claude", repo, dbp)
        code_in(await _call(one, "claim_task", task_id=tid))
        (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")
        await refused(two, dbp, tid)
        assert "+print('v2')" in await _call(one, "claim_task", task_id=tid, path="app.py")
        await _call(one, "add_note", task_id=tid, text="进度")
        assert "+print('v2')" in await _call(one, "claim_task", task_id=tid)  # 第一个会话照旧能取回交接包
        assert "当前状态=review" in await _call(one, "submit_work", task_id=tid, summary="完成")

    async def review(stack):
        one, two = await _open(stack, "claude", repo, dbp), await _open(stack, "claude", repo, dbp)
        await _call(one, "claim_task", task_id=tid)
        await refused(two, dbp, tid, reviewing=True)
        assert "+print('v2')" in await _call(one, "claim_task", task_id=tid, path="app.py")
        assert "当前状态=approve" in await _call(one, "submit_work", task_id=tid, summary="通过", verdict="pass")

    session(implement)
    with nx._tx(dbp) as conn:  # 换成别家实现的，claude 才能评审
        conn.execute("UPDATE tasks SET implementers='codex' WHERE id=?", (tid,))
    session(review)


def test_restarted_process_takes_back_with_code(repo, dbp):
    """验收 2：服务进程重启后，不带或写错领取码都被拒绝，带正确的能接回，之后不用再带。"""
    tid, codes = nx.create_task(dbp, "任务", "规格"), []

    async def before(stack):
        codes.append(code_in(await _call(await _open(stack, "claude", repo, dbp), "claim_task", task_id=tid)))

    async def after(stack):
        s, codex = await _open(stack, "claude", repo, dbp), await _open(stack, "codex", repo, dbp)
        await refused(s, dbp, tid)
        was = snapshot(dbp, tid)
        for bad in ("nxt_" + "0" * 32, codes[0][:-1], "不是领取码", codes[0].upper()):
            err = await _call_err(s, "claim_task", task_id=tid, code=bad)
            assert OTHER in err and "领取码不对" in err and codes[0] not in err
        assert "不能领取" in await _call_err(codex, "claim_task", task_id=tid, code=codes[0])  # 是凭据，不是身份
        assert snapshot(dbp, tid) == was
        text = await _call(s, "claim_task", task_id=tid, code=codes[0])
        assert "你的角色：实现者" in text and code_in(text) == codes[0]
        assert snapshot(dbp, tid)[0] == was[0] and snapshot(dbp, tid)[2][-1]["action"] == "reclaim"
        await _call(s, "add_note", task_id=tid, text="接着做")
        assert OTHER in await _call_err(s, "claim_task", task_id=tid, code="写错")  # 已经接回的会话写错了也拒绝，但不影响它
        assert "当前状态=review" in await _call(s, "submit_work", task_id=tid, summary="完成")

    session(before, after)


def test_code_with_path_takes_back_too(repo, dbp):
    tid, codes = nx.create_task(dbp, "任务", "规格"), []

    async def before(stack):
        codes.append(code_in(await _call(await _open(stack, "claude", repo, dbp), "claim_task", task_id=tid)))
        (repo / "app.py").write_text("print('v2')\n", encoding="utf-8")

    async def after(stack):
        s = await _open(stack, "claude", repo, dbp)
        was = snapshot(dbp, tid)
        assert "+print('v2')" in await _call(s, "claim_task", task_id=tid, path="app.py", code=codes[0])
        assert snapshot(dbp, tid) == was  # 只查看：不记事件
        await _call(s, "add_note", task_id=tid, text="接着做")

    session(before, after)


@pytest.mark.parametrize("how", ["release", "handoff", "submit", "block"])
def test_code_is_void_after_leaving(repo, dbp, gitops, how):
    """验收 3 和规格第 5 条：释放、交还、提交、阻塞以后，另一个会话能领取，旧会话和旧领取码都不能用。"""
    tid = nx.create_task(dbp, "任务", "规格")

    async def go(stack):
        old, other = await _open(stack, "claude", repo, dbp), await _open(stack, "claude", repo, dbp)
        code = code_in(await _call(old, "claim_task", task_id=tid))
        if how == "release":
            nx.release(dbp, gitops, tid)
        elif how == "handoff":
            await _call(old, "handoff_task", task_id=tid, reason="交还")
        elif how == "block":
            nx.block(dbp, gitops, tid)
            nx.unblock(dbp, tid)
        else:
            await _call(old, "submit_work", task_id=tid, summary="完成")
            with nx._tx(dbp) as conn:  # 换成别家实现的，claude 才能评审
                conn.execute("UPDATE tasks SET implementers='codex' WHERE id=?", (tid,))
        was = snapshot(dbp, tid)
        assert "不是 T-001 的 owner" in await _call_err(old, "submit_work", task_id=tid, summary="没人持有时提交")
        assert "已经作废" in await _call_err(other, "claim_task", task_id=tid, code=code)  # 想接回的那次已经结束：不当作新的领取
        assert snapshot(dbp, tid) == was
        new_code = code_in(await _call(other, "claim_task", task_id=tid))
        assert new_code != code
        await refused(old, dbp, tid, reviewing=how == "submit")
        assert "领取码不对" in await _call_err(old, "claim_task", task_id=tid, code=code)
        await _call(other, "add_note", task_id=tid, text="新会话照常")

    session(go)


# ---------- 升级，和旧代码一起用 ----------


def old_claim(dbp, tid, agent="claude"):
    """旧代码的领取：改状态、写 claim 事件，不认识 claims 表。"""
    with closing(nx.connect(dbp)) as conn:
        conn.execute("UPDATE tasks SET status='doing', owner=?, implementers=?, claimed_at=? WHERE id=?", (agent, agent, nx.now(), tid))
        conn.execute("INSERT INTO events(task_id, actor, action, from_status, to_status, created_at) VALUES (?,?,'claim','todo','doing',?)",
                     (tid, agent, nx.now()))


def old_release(dbp, tid):
    """还在运行旧代码的看板释放任务：不会清除 claims 里的记录。"""
    with closing(nx.connect(dbp)) as conn:
        conn.execute("UPDATE tasks SET status='todo', owner=NULL WHERE id=?", (tid,))
        conn.execute("INSERT INTO events(task_id, actor, action, from_status, to_status, created_at) VALUES (?,'human','handoff','doing','todo',?)",
                     (tid, nx.now()))


def test_task_claimed_before_upgrade_continues_until_next_claim(repo, dbp, gitops):
    """规格第 6 条：旧库没有 claims 表，任务已经被领取。同一家的任何会话照旧继续，别家不行；下一次领取开始有领取码。"""
    tid = nx.create_task(dbp, "任务", "规格")
    with closing(nx.connect(dbp)) as conn:
        conn.execute("DROP TABLE claims")
    old_claim(dbp, tid)

    async def go(stack):  # MCP 服务启动时补上 claims 表
        one, two = await _open(stack, "claude", repo, dbp), await _open(stack, "claude", repo, dbp)
        codex = await _open(stack, "codex", repo, dbp)
        text = await _call(one, "claim_task", task_id=tid)
        assert "已领取 T-001（状态=doing）" in text and "领取码" not in text
        await _call(two, "add_note", task_id=tid, text="另一个会话也照旧")
        assert OTHER in await _call_err(two, "claim_task", task_id=tid, code="nxt_" + "0" * 32)
        assert "owner=claude" in await _call_err(codex, "add_note", task_id=tid, text="别家")
        await _call(two, "handoff_task", task_id=tid, reason="交还")
        code_in(await _call(one, "claim_task", task_id=tid))
        await refused(two, dbp, tid)

    session(go)


def test_old_board_and_old_server_together_with_new(repo, dbp):
    """旧看板释放后领取码照样作废；旧代码又领取的任务不会被原来的会话认成自己的。"""
    tid = nx.create_task(dbp, "任务", "规格")

    async def go(stack):
        one, two = await _open(stack, "claude", repo, dbp), await _open(stack, "claude", repo, dbp)
        code = code_in(await _call(one, "claim_task", task_id=tid))
        old_release(dbp, tid)
        old_claim(dbp, tid)
        await refused(one, dbp, tid)
        assert OTHER in await _call_err(two, "claim_task", task_id=tid, code=code)
        await _call(two, "add_note", task_id=tid, text="没有领取码的照旧只看哪一家")
        old_release(dbp, tid)
        code_in(await _call(one, "claim_task", task_id=tid))
        await refused(two, dbp, tid)

    session(go)


# ---------- 不显示领取码 ----------


def test_code_never_reaches_board_events_notes_or_packet(repo, dbp, gitops):
    """验收 5：agent 把领取码写进笔记、交还原因、提交说明，也不会在看板接口、事件、笔记、交接包和任务文档里出现；库里只有哈希。"""
    tid = nx.create_task(dbp, "任务", "规格")
    codes = []

    async def go(stack):
        s, codex = await _open(stack, "claude", repo, dbp), await _open(stack, "codex", repo, dbp)

        async def claim(who):
            text = await _call(who, "claim_task", task_id=tid)
            codes.append(code_in(text))
            assert not claims.CODE.search(text.split("\n\n---\n\n", 1)[1])  # 只在角色说明里，不在交接包里
            return codes[-1]

        code = await claim(s)
        await _call(s, "add_note", task_id=tid, text=f"重启后用 {code} 接回")
        await _call(s, "handoff_task", task_id=tid, reason=f"领取码是 {code}")
        await _call(s, "submit_work", task_id=tid, summary=f"完成 {await claim(s)}")
        code = await claim(codex)
        await _call(codex, "submit_work", task_id=tid, summary=f"通过 {code}", verdict="pass")

    session(go)
    client = board(web.create_app(Config(project=repo, db=dbp, agent=None, web_port=8765, stale_min=45)))
    pages = [client.get(p) for p in ("/api/state", "/api/trails", "/api/tasks/T-001", "/api/auto/state", "/api/security/overview")]
    shown = [p.text for p in pages]
    assert all(p.status_code == 200 for p in pages) and "（领取码已隐藏）" in shown[2]
    with closing(nx.connect(dbp)) as conn:
        dump = "\n".join(conn.iterdump())
    doc = (repo / ".nexus" / "tasks" / "T-001.md").read_text(encoding="utf-8")
    for text in (*shown, dump, doc):
        assert "nxt_" not in text
    saved = re.findall(r"INSERT INTO \"claims\" VALUES\(1,\d+,'([0-9a-f]{64})'\)", dump)
    assert len(set(codes)) == 3 and saved == [claims._hash(codes[-1])]
    assert not any(saved[0] in text for text in shown)  # 哈希也不给


# ---------- 自动流转 ----------


@pytest.fixture
def real_mcp(monkeypatch, project, dbp):
    """假 CLI 通过真实的 MCP 服务领取和提交，每次调起都是新的会话。"""
    monkeypatch.setenv("NEXUS_PROJECT", str(project))
    monkeypatch.setenv("NEXUS_DB", str(dbp))
    monkeypatch.setenv("FAKE_AUTO_QUOTA", quota_sample())
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "mcp+submit")
    monkeypatch.setenv("FAKE_AUTO_CODEX", "mcp+pass")


def held(auto):
    return auto.board_status()["auto_held"]


def test_auto_implement_quota_continue_and_review(first_md, make, dbp, monkeypatch, real_mcp):  # noqa: F811
    """验收 4：第一次实现做到一半额度用完，自动释放；恢复后新的会话接着做、提交，再由另一家评审通过。"""
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "claim+quota")
    auto = make()
    tid = new(auto, "claude")
    assert auto.tick() == "claude first T-001" and status(dbp, tid) == "todo"
    assert nx.task_detail(dbp, tid)["events"][-1]["detail"] == quota.RELEASE and held(auto) is None
    nx.set_agent_limit(dbp, "claude", (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(timespec="seconds"), quota.MEMO)
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "mcp+submit")
    assert auto.tick() == "claude first T-001" and status(dbp, tid) == "review", auto.status()
    assert auto.tick() == "codex review T-001" and status(dbp, tid) == "approve", auto.status()


def test_auto_continues_after_board_interruption(first_md, make, dbp, monkeypatch, real_mcp):  # noqa: F811
    """验收 4：自动会话领取后没有提交就退出，任务显示为自动调起的会话持有；人点「释放并继续」后由新的会话做完。"""
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "claim+error")
    auto = make()
    tid = new(auto, "claude")
    assert auto.tick() == "claude first T-001" and status(dbp, tid) == "doing"
    assert auto.board_status()["interrupted"] == "T-001" and held(auto) == "T-001"
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "mcp+submit")
    restart.recover(auto, tid)
    assert held(auto) is None and auto.tick() == "claude first T-001" and status(dbp, tid) == "review"


def test_auto_held_only_for_its_own_claim(first_md, make, project, dbp, monkeypatch, real_mcp):  # noqa: F811
    """规格第 7 条：自动调起的会话领取的才算；人工会话领取的，或者释放后由人工会话重新领取的，都不算。"""
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "claim+error")
    auto = make()
    tid = new(auto, "claude")
    seen, real = [], auto._invoke

    def invoke(*args, **kw):
        seen.append(held(auto))  # 调起了，还没领取
        result = real(*args, **kw)
        seen.append(held(auto))  # 领取了，调用还没有收尾
        return result

    monkeypatch.setattr(auto, "_invoke", invoke)
    auto.tick()
    assert seen == [None, "T-001"] and held(auto) == "T-001"
    nx.release(dbp, Git(project), tid)
    assert held(auto) is None
    nx.claim(dbp, Git(project), "claude", tid)
    assert held(auto) is None
    (auto.dir / restart.ACTIVE).write_text("坏的", encoding="utf-8")
    assert "auto_held" not in auto.board_status()  # 记录读不了：不写是哪一种


def test_pause_reason_hides_code(first_md, make, project, dbp, monkeypatch):  # noqa: F811
    """CLI 出错时输出的最后一段会写进暂停原因，里面的领取码要去掉。"""
    from nexus.chat import agents

    auto, code = make(), "nxt_" + "a" * 32
    new(auto, "claude")
    monkeypatch.setattr(agents, "invoke", lambda *a, **k: (_ for _ in ()).throw(agents.CliError(f"退出码 3：{code}")))
    assert auto.tick() == "claude first T-001"
    text = json.dumps(auto.board_status(), ensure_ascii=False) + auto.read_log("T-001", "1-claude.log")
    assert "退出码 3：（领取码已隐藏）" in text and code not in text


def test_line_budget():
    """CONFIRMED.md「领取码模块」（2026-12-29）。"""
    assert len((ROOT / "nexus" / "claims.py").read_text(encoding="utf-8").splitlines()) <= 80
