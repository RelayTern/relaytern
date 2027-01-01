"""T-112：看板上的「同步」「重新评审」接口，以及同步以后没有测试结果不能合并。同步本身的判断在 test_sync.py，和自动流转合在一起的
完整流程在 test_auto_sync.py。仓库和任务目录都在 tmp_path 里，看板的自动流转开关一直关着。"""

import subprocess

import pytest

from nexus import config, sync, web, worktree
from nexus import db as nx
from nexus.auto import checks
from nexus.auto import globals as shared

from .conftest import board, commit_all, git
from .test_auto_sync import advance  # 只提交指定的文件：看板启动时生成的 .nexus/chat.toml 不带进去
from .test_merge import MSG, changes, head, last, review, task
from .test_sync import NEXUS_ONLY, OTHER, final, first, g, main, snapshot, start, write  # noqa: F401


@pytest.fixture
def client(main, dbp):  # noqa: F811
    with board(web.create_app(config.Config(project=main, db=dbp, agent=None, stale_min=45, web_port=8765))) as c:
        yield c


def preview(client) -> dict:
    return client.get("/api/tasks/1/commit-preview").json()


def post(client, action: str, **body):
    return client.post(f"/api/tasks/1/{action}", json=body)


def commit_it(client, **body):
    return post(client, "commit", **{"message": MSG, **body})


def sync_it(client, **body):
    return post(client, "sync", **{"message": MSG, "tests_confirmed": True, **body})


def refused(r, *words: str) -> None:
    assert r.status_code == 400 and all(w in r.json()["error"] for w in words), r.text


def passed(dbp, command=("python", "-m", "pytest")) -> None:
    """现在这份清单的全量测试通过了。command 默认就是 test_sync.py 的 AUTO 里已提交的命令。"""
    file = checks.DIRS[shared._key(dbp)] / "T-001" / checks.FILE
    file.parent.mkdir(parents=True, exist_ok=True)
    shared._write(file, {"state": "pass", "manifest": checks._digest(task(dbp)["approve_manifest"]), "command": list(command)})


# ---------- 提交确认框、提示先同步 ----------


def test_target_not_advanced_is_still_one_click(main, dbp, start, client):  # noqa: F811
    start()
    p = preview(client)
    assert (p["sync"]["result"], p["sync"]["count"], p["sync"]["choices"], p["sync"]["problem"]) == (sync.NONE, 0, {}, "")
    assert p["merge"]["problems"] == [] and p["confirm_tests"] is True
    out = sync_it(client).json()
    assert (out["result"], out["done"]) == (sync.NONE, False) and task(dbp)["status"] == "approve"
    assert commit_it(client, tests_confirmed=True).json()["task"]["status"] == "done"


def test_advanced_target_asks_to_sync_instead_of_reset(main, dbp, start, client):  # noqa: F811
    path = start()
    to = advance(main, OTHER)
    p = preview(client)
    assert (p["sync"]["result"], p["sync"]["commit"], p["sync"]["theirs"], p["sync"]["both"]) == (sync.TEST, to, ["later.txt"], [])
    [problem] = p["merge"]["problems"]
    assert "请先「同步」" in problem and "git reset" not in problem and "git branch" not in problem
    r = commit_it(client, tests_confirmed=True)
    refused(r, problem)
    assert "git reset" not in r.json()["error"] and head(main) == to and changes(main) == ""
    out = sync_it(client, tests_confirmed=False).json()  # 刚才已经提交到任务分支：不用再确认
    assert (out["result"], out["done"], out["behind"], out["task"]["status"]) == (sync.TEST, True, 0, "approve")
    assert client.get("/api/state").json()["tasks"][0]["merge"]["step"] == "committed" and (path / "later.txt").exists()
    p = preview(client)
    assert p["sync"]["result"] == sync.NONE and p["committed"] is p["confirm_tests"] is True and p["merge"]["problems"] == []


def test_preview_says_why_it_cannot_judge(main, dbp, start, client):  # noqa: F811
    start()
    git(main, "checkout", "-q", "-b", "elsewhere")
    p = preview(client)
    assert p["sync"]["result"] is None and "不在目标分支 main 上" in p["sync"]["problem"]


# ---------- 没有测试结果就不能合并 ----------


def test_retest_is_required_before_merge(main, dbp, start, client):  # noqa: F811
    """「提交并完成」和「完成」都拒绝；有了测试结果以后用「提交并完成」合并，用「完成」合并的见 test_review_after_sync_also_needs_test。"""
    start()
    to = advance(main, OTHER)
    passed(dbp)  # 同步以前的结果，同步以后不算
    assert sync_it(client, tests_confirmed=False).json()["result"] == sync.TEST
    for action in ("commit", "done"):
        for confirmed in (False, "true", 1, None):  # 只认 JSON true
            refused(post(client, action, message=MSG, tests_confirmed=confirmed), "还没有全量测试通过的结果")
    refused(post(client, "done", force=True), "还没有全量测试通过的结果")  # 「仍然完成」不能代替测试
    passed(dbp, ["python", "-m", "pytest", "-m", "not slow"])  # 清单对得上，跑的却不是已提交的命令（T-120）：合并也不认
    for action in ("commit", "done"):
        refused(post(client, action, message=MSG), "还没有全量测试通过的结果")
    assert head(main) == to and task(dbp)["status"] == "approve"
    passed(dbp)
    assert preview(client)["confirm_tests"] is False
    assert post(client, "commit", message=MSG).status_code == 200
    assert task(dbp)["status"] == "done" and last(dbp) == ("done", "已核对") and (main / "new.txt").exists() and (main / "later.txt").exists()


@pytest.mark.parametrize("action", ["commit", "done"])
def test_human_confirmation_replaces_test_result(main, dbp, start, client, action):  # noqa: F811
    start()
    advance(main, OTHER)
    sync_it(client)
    assert post(client, action, message=MSG, tests_confirmed=True).status_code == 200 and task(dbp)["status"] == "done"


def test_merging_by_hand_does_not_skip_the_test(main, dbp, start, client):  # noqa: F811
    start()
    advance(main, OTHER)
    sync_it(client)
    git(main, "merge", "-q", "--no-ff", "-m", "人自己合并的", "task/T-001")
    refused(post(client, "done"), "还没有标记完成", "还没有全量测试通过的结果")
    assert post(client, "done", tests_confirmed=True).status_code == 200


def test_review_after_sync_also_needs_test(main, g, dbp, start, client):  # noqa: F811
    path = start(first("shared.txt"))
    advance(main, final("shared.txt"))
    assert sync_it(client).json()["task"]["status"] == "review"
    nx.claim(dbp, g, "claude", 1)
    nx.submit(dbp, g, "claude", 1, "通过", verdict="pass")
    refused(commit_it(client), "没有对应这份清单的自动测试通过结果")
    commit_all(path, "人提交任务文档")
    for r in (commit_it(client), post(client, "done")):
        refused(r, "还没有全量测试通过的结果")
    passed(dbp)
    assert preview(client)["confirm_tests"] is False
    assert post(client, "done").status_code == 200
    assert task(dbp)["status"] == "done" and last(dbp) == ("done", "已核对")
    text = (main / "shared.txt").read_text(encoding="utf-8")
    assert text.startswith("任务改的\n") and text.endswith("main 改的\n")


def test_nexus_only_sync_keeps_result(main, dbp, start, client):  # noqa: F811
    """结论是「不用重测」的同步不换清单：原来的结果直接有效，也不多要一次确认。"""
    start()
    raw = task(dbp)["approve_manifest"]
    passed(dbp)
    advance(main, NEXUS_ONLY)
    out = sync_it(client, tests_confirmed=False).json()
    assert (out["result"], out["task"]["approve_manifest"]) == (sync.KEEP, raw) and preview(client)["confirm_tests"] is False
    assert commit_it(client).status_code == 200 and task(dbp)["status"] == "done"


def test_task_never_synced_is_not_affected(main, dbp, start, client):  # noqa: F811
    """人自己在任务目录里提交以后点「完成」，照旧不问测试。"""
    commit_all(start(), "人提交的")
    assert preview(client)["confirm_tests"] is False and post(client, "done").status_code == 200


# ---------- 目标分支又前进 ----------


def test_target_advances_after_sync(main, dbp, start, client):  # noqa: F811
    start()
    advance(main, OTHER)
    sync_it(client)
    passed(dbp)
    newest = advance(main, {"even-later.txt": "x\n"})
    refused(commit_it(client, tests_confirmed=True), "请先「同步」")
    refused(post(client, "done", tests_confirmed=True), "请先「同步」")
    assert head(main) == newest and preview(client)["sync"]["result"] == sync.TEST
    sync_it(client)
    refused(commit_it(client), "还没有全量测试通过的结果")  # 上一次同步以后的结果也不算
    passed(dbp)
    assert commit_it(client).status_code == 200 and head(main, "main^") == newest


def test_target_advances_during_the_last_checks(main, dbp, start, client, monkeypatch):  # noqa: F811
    """点下按钮以后、合并之前目标分支才前进：最后看的就是它，照样不合并。"""
    from nexus import merge
    start()
    real, moved = merge._merging, []
    monkeypatch.setattr(merge, "_merging", lambda at: (at.project == main and not moved and moved.append(advance(main, OTHER)), real(at))[1])
    refused(commit_it(client, tests_confirmed=True), "请先「同步」")
    assert moved == [head(main)]


# ---------- 人的选择：不收提交号 ----------


def test_choice_is_bound_to_what_the_human_saw(main, dbp, start, client):  # noqa: F811
    path = start()
    to = advance(main, {"SPEC.md": "新的规格\n"})
    info = preview(client)["sync"]
    assert (info["result"], info["rules"], set(info["choices"])) == (sync.CHOOSE, ["SPEC.md"], {sync.UNRELATED, sync.REVIEW})
    assert not any(to[:7] in ticket for ticket in info["choices"].values())
    before = snapshot(main, path, dbp)
    out = sync_it(client).json()
    assert (out["result"], out["done"]) == (sync.CHOOSE, False)
    for body in ({"choice": sync.UNRELATED}, {"choice": sync.UNRELATED, "seen": to, "commit": to, "path": str(main)}, {"choice": to}):
        refused(sync_it(client, **body), "这个选择对不上")
    assert snapshot(main, path, dbp) == before
    newest = advance(main, {"SPEC.md": "又改了\n"})
    refused(sync_it(client, choice=info["choices"][sync.UNRELATED]), "这个选择对不上")  # 看的是旧的那个提交
    out = sync_it(client, choice=preview(client)["sync"]["choices"][sync.UNRELATED]).json()
    assert (out["result"], out["done"], worktree.record(dbp, 1)["sync_commit"]) == (sync.TEST, True, newest)
    assert "和本任务无关" in last(dbp)[1]


def test_human_chooses_review(main, dbp, start, client):  # noqa: F811
    start()
    advance(main, {"AGENTS.md": "新的协议\n"})
    out = sync_it(client, choice=preview(client)["sync"]["choices"][sync.REVIEW]).json()
    assert out["task"]["status"] == "review" and last(dbp)[0] == "resync"


def test_request_cannot_pick_commit_or_path(main, dbp, start, client):  # noqa: F811
    start()
    old, to = head(main), advance(main, OTHER)
    out = sync_it(client, commit=old, seen=old, sync=old, path="C:/", worktree="C:/").json()
    assert out["commit"] == to == worktree.record(dbp, 1)["sync_commit"]


# ---------- 冲突、拒绝 ----------


def test_conflict_then_rereview(main, dbp, start, client):  # noqa: F811
    path = start()
    advance(main, {"app.py": "print('main')\n"})
    out = sync_it(client).json()
    assert (out["result"], out["done"], out["conflicts"]) == (sync.CONFLICT, False, ["app.py"])
    refused(post(client, "rereview"), "还没有目标分支 main 最新的")
    subprocess.run(["git", "merge", "main"], cwd=path, capture_output=True, timeout=30)
    write(path, {"app.py": "print('hi main')\n"})
    commit_all(path, "人解决冲突")
    out = client.post("/api/tasks/1/rereview").json()  # 不用请求体
    assert out["done"] and out["task"]["status"] == task(dbp)["status"] == "review"


def test_task_without_dir(main, g, dbp, client):  # noqa: F811
    nx.create_task(dbp, "加功能", "规格")
    review(dbp, g, main)
    assert set(preview(client)) == {"files", "task_md", "message", "problems", "tests"}
    for action in ("sync", "rereview"):
        refused(post(client, action), "没有任务目录")


def test_not_while_tests_are_running(main, dbp, start, client):  # noqa: F811
    path = start()
    advance(main, OTHER)
    before = snapshot(main, path, dbp)
    client.app.state.auto.running = {"task": "T-001", "agent": "nexus", "role": checks.ROLE}
    for action in ("sync", "rereview"):
        refused(post(client, action, message=MSG, tests_confirmed=True), "正在运行全量测试")
    client.app.state.auto.running = None
    assert snapshot(main, path, dbp) == before and sync_it(client).json()["done"]
