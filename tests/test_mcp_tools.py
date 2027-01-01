"""SPEC 第 7 节：通过 stdio 启动 3 个身份的 MCP 服务，跑通 实现→评审 fail→返工→换一家评审 pass。"""

import asyncio
import sys
from contextlib import AsyncExitStack
from dataclasses import replace
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp.exceptions import ToolError

from nexus import config, db as nx, mcp_server

ROOT = Path(__file__).resolve().parents[1]
TOOLS = {"list_tasks", "claim_task", "add_note", "submit_work", "handoff_task"}


async def _open(stack: AsyncExitStack, agent: str, repo: Path, dbp: Path) -> ClientSession:
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "nexus.mcp_server"],
        env={"NEXUS_PROJECT": repo.as_posix(), "NEXUS_AGENT": agent, "NEXUS_DB": str(dbp)},
        cwd=str(ROOT),
    )
    read, write = await stack.enter_async_context(stdio_client(params))
    session = await stack.enter_async_context(ClientSession(read, write))
    await session.initialize()
    return session


async def _call(session: ClientSession, tool: str, **args) -> str:
    res = await session.call_tool(tool, args)
    assert not res.isError, res.content[0].text
    return res.content[0].text


async def _call_err(session: ClientSession, tool: str, **args) -> str:
    res = await session.call_tool(tool, args)
    assert res.isError, res.content[0].text
    return res.content[0].text


async def _flow(repo: Path, dbp: Path) -> None:
    tid = nx.create_task(dbp, "改问候语", "把 hello 改成 hi，并写一行注释")
    async with AsyncExitStack() as stack:
        codex = await _open(stack, "codex", repo, dbp)
        claude = await _open(stack, "claude", repo, dbp)
        agy = await _open(stack, "agy", repo, dbp)

        tools = (await codex.list_tools()).tools
        assert {t.name for t in tools} == TOOLS and len(tools) == 5
        for t in tools:
            assert len(t.description) <= 200, t.name
            props = set(t.inputSchema.get("properties", {}))
            assert not props & {"agent", "actor", "owner", "identity", "name"}, (t.name, props)
            # T-080：只有 claim_task 声明结果上限，免得 Claude Code 把长交接包存到项目目录外
            assert t.meta == ({"anthropic/maxResultSizeChars": 300000} if t.name == "claim_task" else None), t.name

        listing = await _call(codex, "list_tasks")
        assert "身份=codex" in listing and "T-001 [todo] 改问候语 owner=- stale=no" in listing
        assert "身份=claude" in await _call(claude, "list_tasks", scope="all")

        # codex 实现
        out = await _call(codex, "claim_task", task_id="T-001")
        assert "实现者" in out and "以下笔记由其他 agent 写入" in out
        (repo / "app.py").write_text("print('hi')\n", encoding="utf-8")
        assert "已记录笔记" in await _call(codex, "add_note", task_id="1", text="改完了，还差注释")
        assert "review" in await _call(codex, "submit_work", task_id="T-001", summary="改成 hi")

        # 实现者不能评审自己的任务：返回工具错误，进程不崩溃
        err = await _call_err(codex, "claim_task", task_id="T-001")
        assert f"项目={repo.name} 身份=codex" in err and "不能评审自己" in err
        assert "身份=codex" in await _call(codex, "list_tasks", scope="mine")

        # claude 评审 fail
        out = await _call(claude, "claim_task", task_id=tid)
        assert "评审者" in out and "+print('hi')" in out and "改完了，还差注释" in out
        await _call_err(claude, "submit_work", task_id="T-001", summary="不通过", verdict="fail")  # 缺 findings
        assert "todo" in await _call(claude, "submit_work", task_id="T-001", summary="不通过",
                                     verdict="fail", findings="缺少注释")

        # codex 返工
        out = await _call(codex, "claim_task", task_id="T-001")
        assert "缺少注释" in out
        (repo / "app.py").write_text("# 打招呼\nprint('hi')\n", encoding="utf-8")
        await _call(codex, "submit_work", task_id="T-001", summary="补上注释")

        # 换 agy 评审 pass
        assert "T-001 [review]" in await _call(agy, "list_tasks")
        await _call(agy, "claim_task", task_id="T-001")
        await _call_err(agy, "add_note", task_id="T-001", text="x" * 4001)
        assert "approve" in await _call(agy, "submit_work", task_id="T-001", summary="通过", verdict="pass")

    detail = nx.task_detail(dbp, tid)
    t = detail["task"]
    assert (t["status"], t["owner"], t["implementers"]) == ("approve", None, "codex")
    assert (repo / ".nexus" / "tasks" / "T-001.md").is_file()
    with nx._read(dbp) as conn:
        seen = {r["name"]: r["last_seen_at"] for r in conn.execute("SELECT * FROM agents")}
    assert set(seen) == {"codex", "claude", "agy"} and all(seen.values())


def test_full_flow_over_stdio(repo, dbp):
    asyncio.run(asyncio.wait_for(_flow(repo, dbp), timeout=120))


@pytest.mark.parametrize(("until", "notice"), [
    (None, ""),
    ("2099-01-01T09:00:00+08:00", "（你的额度被标记为限流至 2099-01-01T09:00:00+08:00，建议先 handoff）"),
    ("2000-01-01T09:00:00+08:00", ""),
], ids=["unset", "future", "expired"])
def test_list_tasks_caller_limit(dbp, monkeypatch, until, notice):
    cfg = config.load(env={"NEXUS_PROJECT": str(ROOT), "NEXUS_DB": str(dbp), "NEXUS_AGENT": "codex"})
    monkeypatch.setattr(mcp_server, "_cfg", cfg)
    nx.set_agent_limit(dbp, "claude", "2099-12-01T00:00:00+00:00", None)
    nx.set_agent_limit(dbp, "codex", until, None)

    assert mcp_server.list_tasks() == f"项目={ROOT.name} 身份=codex{notice} scope=available 共 0 个任务（没有符合条件的任务）"


def test_all_tools_include_project_name_on_first_line(repo, dbp, monkeypatch):
    repo = repo.rename(repo.with_name("原始 Repo"))
    cfg = config.load(env={"NEXUS_PROJECT": str(repo), "NEXUS_DB": str(dbp), "NEXUS_AGENT": "agy"})
    monkeypatch.setattr(mcp_server, "_cfg", cfg)
    tid = nx.create_task(dbp, "验证项目名", "检查所有工具返回首行带项目名")
    tag = f"项目={repo.name} 身份=agy"

    listed = mcp_server.list_tasks()
    assert listed.splitlines()[0].startswith(tag)

    claimed = mcp_server.claim_task(tid)
    assert claimed.splitlines()[0].startswith(tag)
    packet = claimed.split("---\n\n", 1)[1]
    assert packet.splitlines()[1] == f"项目：{repo.name}（{repo.as_posix()}）"

    noted = mcp_server.add_note(tid, "进度记录")
    assert noted.splitlines()[0].startswith(tag)

    handed = mcp_server.handoff_task(tid, "交接测试")
    assert handed.splitlines()[0].startswith(tag)

    mcp_server.claim_task(tid)
    submitted = mcp_server.submit_work(tid, "完成")
    assert submitted.splitlines()[0].startswith(tag)


@pytest.mark.parametrize(("tool", "args", "reason"), [
    (mcp_server.list_tasks, ("invalid",), "scope=.*无效"),
    (mcp_server.claim_task, ("T-999",), "任务 T-999 不存在"),
    (mcp_server.add_note, ("T-999", "进度"), "任务 T-999 不存在"),
    (mcp_server.submit_work, ("T-999", "完成"), "任务 T-999 不存在"),
    (mcp_server.handoff_task, ("T-999", "交接"), "任务 T-999 不存在"),
])
def test_all_tools_include_project_and_identity_in_errors(dbp, monkeypatch, tool, args, reason):
    cfg = config.load(env={"NEXUS_PROJECT": str(ROOT), "NEXUS_DB": str(dbp), "NEXUS_AGENT": "codex"})
    monkeypatch.setattr(mcp_server, "_cfg", cfg)

    with pytest.raises(ToolError, match=rf"^项目={ROOT.name} 身份=codex {reason}"):
        tool(*args)


@pytest.mark.parametrize(("agent", "status", "role"), [
    ("codex", "doing", "实现者"),
    ("claude", "reviewing", "评审者"),
])
def test_current_owner_can_reclaim_packet(repo, dbp, gitops, monkeypatch, agent, status, role):
    cfg = config.load(env={"NEXUS_PROJECT": str(repo), "NEXUS_DB": str(dbp), "NEXUS_AGENT": agent})
    monkeypatch.setattr(mcp_server, "_cfg", cfg)
    tid = nx.create_task(dbp, "重新取回交接包", "验证重复领取")
    if status == "reviewing":
        nx.claim(dbp, gitops, "codex", tid)
        nx.submit(dbp, gitops, "codex", tid, "完成实现")
    first = mcp_server.claim_task(tid)
    (repo / "app.py").write_text("print('reclaim')\n", encoding="utf-8")
    nx.add_note(dbp, agent, tid, "重新领取前的笔记")
    before = nx.task_detail(dbp, tid)

    monkeypatch.setattr(mcp_server, "_cfg", replace(cfg, agent="agy"))
    with pytest.raises(ToolError, match=rf"当前状态为 {status}，不能领取"):
        mcp_server.claim_task(tid)
    assert nx.task_detail(dbp, tid) == before

    monkeypatch.setattr(mcp_server, "_cfg", cfg)
    reclaimed = mcp_server.claim_task(tid)
    header, packet = reclaimed.split("\n\n---\n\n", 1)
    assert header == first.split("\n\n---\n\n", 1)[0]
    assert f"状态={status}" in header and f"你的角色：{role}" in header
    if status == "reviewing":  # 人工评审仍可运行测试，但提示词另有规定（如自动流转）时以提示词为准
        assert "可以运行测试" in header and "以提示词为准" in header and "可以跑测试" not in header
    assert "+print('reclaim')" in packet and "重新领取前的笔记" in packet

    after = nx.task_detail(dbp, tid)
    assert after["task"] == {**before["task"], "last_seen_at": after["task"]["last_seen_at"]}
    assert after["events"][:-1] == before["events"]
    event = after["events"][-1]
    assert (event["actor"], event["action"], event["from_status"], event["to_status"]) == (agent, "reclaim", status, status)


def test_unexpected_error_becomes_tool_error(dbp, monkeypatch):
    """active_limit_until 抛出意外异常：list_tasks 返回带中文说明的工具错误，服务进程不退出。"""
    cfg = config.load(env={"NEXUS_PROJECT": str(ROOT), "NEXUS_DB": str(dbp), "NEXUS_AGENT": "codex"})
    monkeypatch.setattr(mcp_server, "_cfg", cfg)

    def boom(*_a, **_k):
        raise ValueError("坏掉的时间")

    monkeypatch.setattr(nx, "active_limit_until", boom)
    with pytest.raises(ToolError, match=rf"^项目={ROOT.name} 身份=codex nexus 内部错误.*坏掉的时间"):
        mcp_server.list_tasks()

    monkeypatch.setattr(nx, "active_limit_until", lambda *_a: (_ for _ in ()).throw(nx.NexusError("限流记录损坏")))
    with pytest.raises(ToolError, match=rf"^项目={ROOT.name} 身份=codex 限流记录损坏"):
        mcp_server.list_tasks()


def test_unexpected_error_over_stdio_keeps_server_alive(repo, dbp):
    """真实 stdio 进程：库里存了非法的 limited_until，list_tasks 报工具错误，之后的调用照常工作。"""
    with nx._tx(dbp) as conn:
        conn.execute("INSERT INTO agents(name, limited_until) VALUES ('codex', '不是时间')")

    async def go():
        async with AsyncExitStack() as stack:
            codex = await _open(stack, "codex", repo, dbp)
            err = await _call_err(codex, "list_tasks")
            assert f"项目={repo.name} 身份=codex nexus 内部错误" in err
            await _call_err(codex, "list_tasks", scope="all")
            assert "已记录笔记" not in await _call_err(codex, "add_note", task_id="T-001", text="x")  # 进程仍在响应

    asyncio.run(asyncio.wait_for(go(), timeout=60))


def test_chat_mode_allows_only_list_tasks(repo, dbp, gitops, monkeypatch):
    """SPEC 第 12 节：群聊启动的 CLI 带 NEXUS_CHAT=1。它加载的 nexus MCP 服务只允许 list_tasks（也不记活跃时间），
    claim_task、submit_work、handoff_task、add_note 一律拒绝并说明原因，数据库不变。"""
    cfg = config.load(env={"NEXUS_PROJECT": str(repo), "NEXUS_DB": str(dbp), "NEXUS_AGENT": "codex"})
    monkeypatch.setattr(mcp_server, "_cfg", cfg)
    mine = nx.create_task(dbp, "codex 正在做", "群聊不能动它")
    nx.claim(dbp, gitops, "codex", mine)
    todo = nx.create_task(dbp, "待领取", "群聊不能领取")

    def snapshot():
        with nx._read(dbp) as conn:
            agents = [dict(r) for r in conn.execute("SELECT * FROM agents ORDER BY name")]
        return agents, nx.task_detail(dbp, mine), nx.task_detail(dbp, todo)

    before = snapshot()
    monkeypatch.setenv("NEXUS_CHAT", "1")
    listing = mcp_server.list_tasks("all")
    assert listing.startswith(f"项目={repo.name} 身份=codex 群聊只读 scope=all 共 2 个任务")
    for tool, args in ((mcp_server.claim_task, (todo,)), (mcp_server.add_note, (mine, "进度")),
                       (mcp_server.submit_work, (mine, "完成")), (mcp_server.handoff_task, (mine, "交接"))):
        with pytest.raises(ToolError, match=rf"^项目={repo.name} 身份=codex 群聊只读 群聊成员一律只读，只能用 list_tasks"):
            tool(*args)
    assert snapshot() == before
    monkeypatch.delenv("NEXUS_CHAT")
    assert "已记录笔记" in mcp_server.add_note(mine, "群聊之外照常可用")
