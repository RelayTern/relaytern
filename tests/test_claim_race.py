"""SPEC 第 10 节：2 个进程并发领取同一个任务 200 轮，重复领取次数必须为 0。"""

import multiprocessing as mp
from contextlib import closing
from pathlib import Path

import pytest

from nexus import db as nx
from nexus.gitops import Git

ROUNDS = 200
TIMEOUT = 60


def _worker(agent: str, dbp: str, repo: str, barrier, task_id, results) -> None:
    git = Git(Path(repo))
    for _ in range(ROUNDS):
        barrier.wait(TIMEOUT)  # 主进程建好任务后同时放行
        try:
            nx.claim(Path(dbp), git, agent, task_id.value)
            results.put((task_id.value, agent, "ok"))
        except nx.NexusError as e:
            results.put((task_id.value, agent, f"err:{e}"))
        except Exception as e:  # 非业务异常（如 database is locked）也要上报，不能吞掉
            results.put((task_id.value, agent, f"crash:{type(e).__name__}:{e}"))


@pytest.mark.slow
def test_two_processes_claim_race(dbp, gitops, repo):
    ctx = mp.get_context("spawn")
    barrier = ctx.Barrier(3)
    task_id = ctx.Value("i", 0)
    results = ctx.Queue()
    procs = [ctx.Process(target=_worker, args=(a, str(dbp), str(repo), barrier, task_id, results), daemon=True)
             for a in ("codex", "claude")]
    for p in procs:
        p.start()

    duplicates = 0
    try:
        for _ in range(ROUNDS):
            tid = nx.create_task(dbp, "抢任务", "并发领取测试")
            task_id.value = tid
            barrier.wait(TIMEOUT)
            outcomes = [results.get(timeout=TIMEOUT) for _ in procs]
            assert all(o[0] == tid for o in outcomes), outcomes
            assert not any(o[2].startswith("crash") for o in outcomes), outcomes
            wins = [o for o in outcomes if o[2] == "ok"]
            duplicates += max(0, len(wins) - 1)
            assert len(wins) == 1, outcomes
            t = nx.task_detail(dbp, tid)["task"]
            assert (t["status"], t["owner"]) == ("doing", wins[0][1])
            nx.release(dbp, gitops, tid)
            nx.block(dbp, gitops, tid)  # 腾出在途位置
    finally:
        for p in procs:
            p.join(TIMEOUT)
            if p.is_alive():
                p.terminate()

    assert duplicates == 0
    with closing(nx.connect(dbp)) as conn:
        claims = conn.execute("SELECT task_id, COUNT(*) FROM events WHERE action='claim' GROUP BY task_id").fetchall()
    assert len(claims) == ROUNDS and all(c[1] == 1 for c in claims)
