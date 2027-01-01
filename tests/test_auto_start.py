"""T-021 自动开工：新建任务时选实现方（Claude / Codex）并勾选「创建后自动开工」，调度器自动调起第一次实现（nexus/auto/starter.py）。

沿用 test_auto.py 的假 CLI（fake_clis：claude / codex / agy 换成 python fake_auto_cli.py）、临时项目和看板：测试绝不会启动真实的 CLI。
tick() 同步执行一次调度，测试不依赖后台线程的时机。
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import time
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from nexus import config as nx_config, db as nx, reply, web
from nexus.auto import scheduler, starter
from nexus.auto.scheduler import Auto
from nexus.db import NexusError
from nexus.gitops import Git
from nexus.tools.attach import attach

from .conftest import board, commit_all, empty_repo, git, init_repo
from .test_auto import (FIXED, NODE, PAGE, ROOT, SCRIPT, TEMPLATES, app_client, calls, draft_command, fake_clis, js_function,  # noqa: F401
                        make, project, snapshot, status, to_review)


@pytest.fixture
def first_md(project) -> Path:
    """第一次实现的模板。用了这个 fixture 的测试，project 里已经放好并提交了它（test_auto.py 的 first_repo）。"""
    path = project / ".nexus" / "auto" / "first.md"
    assert path.read_bytes() == (TEMPLATES / "auto" / "first.md").read_bytes()
    return path


TITLE, SPEC = "自动开工测试", "## 验收标准\n- 测试通过"


def new(auto: Auto, implementer: str = "claude", auto_start: bool = True, title: str = TITLE) -> int:
    """看板表单新建任务（与 POST /api/auto/tasks 同一个入口）。"""
    res = starter.create(auto, {"title": title, "spec": SPEC, "implementer": implementer, "auto_start": auto_start})
    assert (res["implementer"], res["auto_start"]) == (implementer, auto_start)
    return res["id"]


def marks(auto: Auto) -> dict:
    path = auto.dir / "starts.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def sha(title: str, spec: str) -> str:
    """标记里的 hash：标题和规格编成 JSON 数组再取 SHA-256（独立算一遍，固定 starts.json 的格式）。"""
    return hashlib.sha256(json.dumps([title, spec], ensure_ascii=False).encode("utf-8")).hexdigest()


def finish(dbp: Path, project: Path, tid: int) -> None:
    """人工确认：提交改动，把 approve 的任务标记完成（之后没有在途任务）。"""
    commit_all(project, f"T-{tid:03d}")
    nx.mark_done(dbp, Git(project), tid)


# ---------- 只有勾选了的任务自动开工；实现方就是所选的那个 ----------


@pytest.mark.parametrize("impl,reviewer", [("claude", "codex"), ("codex", "claude")])
def test_only_checked_task_is_started_by_chosen_implementer(first_md, make, project, dbp, tmp_path, monkeypatch, impl, reviewer):
    monkeypatch.setenv(f"FAKE_AUTO_{impl.upper()}", "submit")
    monkeypatch.setenv(f"FAKE_AUTO_{reviewer.upper()}", "pass")
    auto = make()
    old = nx.create_task(dbp, "旧接口新建的任务", "规格")  # POST /api/tasks：没有自动开工
    unchecked = new(auto, impl, auto_start=False)
    checked = new(auto, impl)
    assert (old, unchecked, checked) == (1, 2, 3) and set(marks(auto)) == {"T-003"}
    assert auto.tick() == f"{impl} first T-003" and status(dbp, checked) == "review"
    [c] = calls(tmp_path)
    assert c["name"] == impl and c["task"] == "T-003" and Path(c["cwd"]).resolve() == project.resolve() and c["chat"] is None
    assert c["args"] == draft_command(impl, "implement")[1:] + (FIXED if impl == "claude" else [])
    template = first_md.read_text(encoding="utf-8")
    assert c["prompt"].rstrip("\n") == template.replace("{task}", "T-003").replace("{round}", "1").replace(
        "{max_rounds}", "3").replace("{project}", project.name).rstrip("\n")  # 用的是 first.md，不是返工的 implement.md
    assert "第一次实现" in c["prompt"] and "评审意见" not in c["prompt"] and 'claim_task("T-003")' in c["prompt"]
    st = auto.status()
    assert (st["runs"], st["tasks"]["T-003"]["rounds"], st["tasks"]["T-003"]["logs"], st["halt"]) == (1, 0, [f"1-{impl}.log"], "")
    assert auto.tick() == f"{reviewer} review T-003" and status(dbp, checked) == "approve"  # 之后走原有的自动评审
    finish(dbp, project, checked)
    assert auto.tick() is None and auto.tick() is None and len(calls(tmp_path)) == 2  # 没勾的两个任务一直不会被自动开工
    assert status(dbp, old) == status(dbp, unchecked) == "todo" and set(auto.status()["tasks"]) == {"T-003"}


@pytest.fixture(scope="module")
def inherited_project(tmp_path_factory):
    """运行 pytest 的终端里本来就有的 NEXUS_PROJECT：在每个测试自己的 fixture 之前设好，指向和测试无关的仓库。"""
    other = init_repo(tmp_path_factory.mktemp("inherited") / "other")
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("NEXUS_PROJECT", str(other))
        yield other


def test_fake_cli_never_touches_inherited_project(inherited_project, first_md, make, project, dbp, monkeypatch):
    """T-105 评审：假 CLI 只在本次测试的临时项目里领取和提交，终端里设着的 NEXUS_PROJECT 不起作用。"""
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    before = snapshot(inherited_project)
    auto = make()
    new(auto)
    assert [auto.tick(), auto.tick()] == ["claude first T-001", "codex review T-001"] and snapshot(inherited_project) == before
    assert status(dbp, 1) == "approve" and nx.task_detail(dbp, 1)["task"]["base_commit"] == Git(project).head()
    assert (project / ".nexus" / "tasks" / "T-001.md").is_file()


def test_mark_counts_only_for_the_task_it_was_made_for(first_md, make, dbp, tmp_path):
    """标记里记着任务的创建时间：任务库重建、编号从 1 重新开始时，旧标记不会落到没勾选的新任务上；新建下一个勾选的任务时顺便去掉。"""
    auto = make()
    old = {"agent": "claude", "created_at": "2020-01-01T00:00:00+00:00", "hash": sha("没勾选的新任务", "规格")}
    (auto.dir / "starts.json").write_text(json.dumps({"T-001": old}), encoding="utf-8")
    nx.create_task(dbp, "没勾选的新任务", "规格")
    assert auto.tick() is None and auto.tick() is None and calls(tmp_path) == []
    new(auto, "codex")
    assert marks(auto) == {"T-002": {"agent": "codex", "created_at": nx.task_detail(dbp, 2)["task"]["created_at"], "hash": sha(TITLE, SPEC)}}


@pytest.mark.parametrize("title,spec", [("重建后的另一个任务", SPEC), (TITLE, "## 验收标准\n- 另一份规格"), ("另一个", "另一份")])
def test_rebuilt_db_same_id_same_second_other_content_is_not_started(first_md, make, dbp, tmp_path, monkeypatch, title, spec):
    """评审复现：任务库重建后，同号、同一秒创建、但标题或规格不同的任务。标记里的哈希对不上：不是同一个任务，标记无效，不开工
    （也不是格式问题，开关照常开着）；下一次勾选新建时顺便去掉这条旧标记。"""
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    monkeypatch.setattr(nx, "now", lambda: "2026-12-07T13:24:27+00:00")  # 两个库里的任务都在同一秒创建
    auto = make()
    new(auto, "claude")
    old = marks(auto)["T-001"]
    for f in dbp.parent.iterdir():  # 重建任务库：删掉库文件（连同 -wal / -shm），重新建库，编号从 1 开始
        f.unlink()
    nx.init_db(dbp)
    assert nx.create_task(dbp, title, spec) == 1
    rebuilt = nx.task_detail(dbp, 1)["task"]
    assert (rebuilt["created_at"], rebuilt["status"]) == (old["created_at"], "todo") and old["hash"] != sha(title, spec)  # 只有内容不同
    assert auto.tick() is None and auto.tick() is None and calls(tmp_path) == [] and status(dbp, 1) == "todo"
    st = auto.status()
    assert st["enabled"] is True and st["halt"] == "" and "T-001" not in st["tasks"] and st["runs"] == 0
    new(auto, "codex", title="重建后勾选的任务")
    assert marks(auto) == {"T-002": {"agent": "codex", "created_at": old["created_at"], "hash": sha("重建后勾选的任务", SPEC)}}
    monkeypatch.setenv("FAKE_AUTO_CODEX", "submit")
    assert auto.tick() == "codex first T-002" and status(dbp, 2) == "review" and status(dbp, 1) == "todo"
    assert [c["task"] for c in calls(tmp_path)] == ["T-002"]


# ---------- 第一次实现之后走现有的自动评审和返工 ----------


def test_first_implementation_then_existing_review_and_rework(first_md, make, dbp, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    auto = make()
    tid = new(auto, "claude")
    assert auto.tick() == "claude first T-001" and status(dbp, tid) == "review"
    assert auto.tick() == "codex review T-001" and status(dbp, tid) == "todo"
    assert auto.tick() == "claude implement T-001" and status(dbp, tid) == "review"  # 返工用原来的 implement.md
    rework = calls(tmp_path)[2]
    assert "最近一次评审意见" in rework["prompt"] and "第 2 轮" in rework["prompt"]
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    assert auto.tick() == "codex review T-001" and status(dbp, tid) == "approve"
    st = auto.status()
    assert st["tasks"]["T-001"]["logs"] == ["1-claude.log", "1-codex.log", "2-claude.log", "2-codex.log"]
    assert (st["tasks"]["T-001"]["rounds"], st["runs"], st["halt"]) == (2, 4, "")
    assert auto.tick() is None and len(calls(tmp_path)) == 4  # approve 后停下等人工确认


@pytest.mark.parametrize("lang", [None, "zh", "en"])
def test_prompts_follow_the_reply_language(first_md, make, project, dbp, tmp_path, monkeypatch, lang):
    """T-153：第一次实现、评审、返工的提示词，中文项目（没设过的也是）就是模板原文，英文项目只在最末尾多一段。"""
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    if lang:
        reply.choose(dbp, lang)
    auto = make()
    new(auto, "claude")
    assert [auto.tick() for _ in range(3)] == ["claude first T-001", "codex review T-001", "claude implement T-001"]
    for call, role, no in zip(calls(tmp_path), ("first", "review", "implement"), ("1", "1", "2"), strict=True):
        text = (project / ".nexus" / "auto" / f"{role}.md").read_text(encoding="utf-8")
        for name, value in {"task": "T-001", "round": no, "max_rounds": "3", "project": project.name}.items():
            text = text.replace("{%s}" % name, value)
        assert call["prompt"] == text + (reply.TAIL if lang == "en" else ""), role


# ---------- 计入每日调用次数和轮数；交还、超时、状态没变的处理与返工相同 ----------


def test_handoff_counts_a_round_then_next_attempt_and_review(first_md, make, dbp, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "handoff")
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    auto = make()
    tid = new(auto, "claude")
    assert auto.tick() == "claude first T-001" and status(dbp, tid) == "todo"
    t = auto.status()["tasks"]["T-001"]
    assert (t["rounds"], t["paused"], auto.status()["runs"]) == (1, "", 1)  # 交还也算一轮，不暂停；今日调用加一
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    assert auto.tick() == "claude first T-001" and status(dbp, tid) == "review"  # 交还之后接着自动做
    assert "第一次实现（自动第 2 轮" in calls(tmp_path)[1]["prompt"]
    assert auto.tick() == "codex review T-001" and status(dbp, tid) == "approve"
    st = auto.status()
    assert st["tasks"]["T-001"]["logs"] == ["1-claude.log", "2-claude.log", "2-codex.log"]
    assert (st["tasks"]["T-001"]["rounds"], st["runs"]) == (2, 3)


def test_two_handoffs_pause_and_resume_starts_again(first_md, make, project, dbp, tmp_path, monkeypatch):
    """T-155：第一次实现也一样。人释放的不算；连续交还两次暂停，点「继续」重新计数、照常自动开工。"""
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "handoff")
    auto, git_ = make(max_rounds=10), Git(project)
    tid = new(auto, "claude")
    assert auto.tick() == "claude first T-001"
    nx.claim(dbp, git_, "claude", tid)
    nx.release(dbp, git_, tid)
    assert auto.tick() == "claude first T-001" and auto.status()["tasks"]["T-001"]["paused"] == ""
    assert auto.tick() is None and auto.status()["tasks"]["T-001"]["paused"].startswith(scheduler.HANDOFFS + "。AI 最近一次交还的原因：额度快用完。")
    auto.resume("T-001")
    assert auto.tick() == "claude first T-001" and auto.status()["tasks"]["T-001"]["paused"] == ""
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    assert auto.tick() == "claude first T-001" and status(dbp, tid) == "review" and len(calls(tmp_path)) == 4


@pytest.mark.parametrize("how", ["submit", "block"])
def test_paused_after_two_handoffs_can_still_be_handled_by_human(first_md, make, project, dbp, tmp_path, monkeypatch, how):
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "handoff")
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    auto, git_ = make(max_rounds=10), Git(project)
    tid = new(auto, "claude")
    assert auto.tick() == "claude first T-001" and auto.tick() == "claude first T-001"
    assert auto.tick() is None and auto.tick() is None and len(calls(tmp_path)) == 2 and status(dbp, tid) == "todo"
    st = auto.status()
    assert st["tasks"]["T-001"]["paused"].startswith(scheduler.HANDOFFS) and (st["tasks"]["T-001"]["rounds"], st["runs"]) == (2, 2)
    if how == "submit":  # 人工让 agent 提交，任务进入评审
        nx.claim(dbp, git_, "claude", tid)
        (project / "app.py").write_text("print('人工会话')\n", encoding="utf-8")
        nx.submit(dbp, git_, "claude", tid, "人工会话提交")
    else:
        nx.block(dbp, git_, tid, "先放着")
    st = auto.resume("T-001")
    assert st["tasks"]["T-001"]["paused"] == "" and st["tasks"]["T-001"]["rounds"] == 0
    if how == "block":
        nx.unblock(dbp, tid)
        assert auto.tick() is None and len(calls(tmp_path)) == 2  # 阻塞过的任务不再自动开工，等人工安排
        return
    assert auto.tick() == "codex review T-001" and status(dbp, tid) == "approve"


def test_max_rounds_applies_to_first_implementation(first_md, make, dbp, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "handoff")
    auto = make(max_rounds=1)
    tid = new(auto, "claude")
    assert auto.tick() == "claude first T-001" and auto.tick() is None and auto.tick() is None
    t = auto.status()["tasks"]["T-001"]
    assert "已达自动轮数上限，等你决定（上限 1 轮）" in t["paused"] and t["rounds"] == 1 and len(calls(tmp_path)) == 1
    assert status(dbp, tid) == "todo"


@pytest.mark.parametrize("mode,reason", [("noop", "没有报错"), ("error", "退出码 3"), ("hang", "超过 2 秒没有完成")])
def test_first_implementation_without_state_change_pauses_and_never_retries(first_md, make, dbp, tmp_path, monkeypatch, mode, reason):
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", mode)
    auto = make(timeout_claude=2)
    tid = new(auto, "claude")
    assert auto.tick() == "claude first T-001"
    paused = auto.status()["tasks"]["T-001"]["paused"]
    assert "claude 第一次实现结束后 T-001 的状态没有按预期变化（现在是 todo）" in paused and reason in paused and "不自动重试" in paused
    assert auto.tick() is None and auto.tick() is None and len(calls(tmp_path)) == 1 and status(dbp, tid) == "todo"
    assert (auto.status()["tasks"]["T-001"]["rounds"], auto.status()["runs"]) == (0, 1)
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    auto.resume("T-001")  # 人看过之后点「继续」：再调起一次
    assert auto.tick() == "claude first T-001" and status(dbp, tid) == "review"


# ---------- 有在途任务、开关关着、达到每日上限、任务暂停时都不开工 ----------


def test_in_flight_task_holds_auto_start(first_md, make, project, dbp, tmp_path, monkeypatch):
    """另一个任务在途（approve 等人确认、人工会话 doing）时不开工；在途任务走完、人工会话交还之后才开工。"""
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    auto, git_ = make(), Git(project)
    manual = to_review(dbp, project, "claude")
    tid = new(auto, "claude")
    assert auto.tick() == "codex review T-001" and status(dbp, manual) == "approve"
    assert auto.tick() is None and auto.tick() is None and len(calls(tmp_path)) == 1
    finish(dbp, project, manual)
    nx.claim(dbp, git_, "codex", tid)  # 人工开的会话先领走了 T-002
    assert auto.tick() is None and len(calls(tmp_path)) == 1
    nx.handoff(dbp, git_, "codex", tid, "人工会话没做完")
    assert auto.tick() == "claude first T-002" and status(dbp, tid) == "review"
    assert [c["task"] for c in calls(tmp_path)] == ["T-001", "T-002"]


def test_switch_off_holds_auto_start(first_md, project, dbp, nexus_data, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    auto = Auto(project, dbp, nexus_data, interval=None)  # 每次启动看板开关都是关
    try:
        tid = new(auto, "claude")
        assert auto.tick() is None
        auto.enable(True)
        auto.enable(False)
        assert auto.tick() is None and calls(tmp_path) == [] and status(dbp, tid) == "todo"
        auto.enable(True)
        assert auto.tick() == "claude first T-001" and status(dbp, tid) == "review"
    finally:
        auto.close()


def test_daily_limit_holds_auto_start_until_next_day(first_md, make, dbp, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "handoff")
    auto = make(daily_runs=1)
    tid = new(auto, "claude")
    assert auto.tick() == "claude first T-001" and status(dbp, tid) == "todo"
    assert auto.tick() is None and len(calls(tmp_path)) == 1 and auto.status()["runs"] == 1
    path = auto.dir / "state.json"
    saved = json.loads(path.read_text(encoding="utf-8"))
    path.write_text(json.dumps({**saved, "day": (date.today() - timedelta(days=1)).isoformat()}), encoding="utf-8")  # 到了第二天
    assert auto.tick() == "claude first T-001" and auto.status()["runs"] == 1


def test_paused_task_is_not_started_and_only_holds_itself(first_md, make, dbp, tmp_path, monkeypatch):
    """多个待自动开工的任务按编号一次开一个；暂停的任务不再开工，也不挡编号更大的任务。"""
    auto = make()  # claude 默认 noop：没领取也没提交
    first, second = new(auto, "claude"), new(auto, "claude")
    assert auto.tick() == "claude first T-001" and "状态没有按预期变化" in auto.status()["tasks"]["T-001"]["paused"]
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    assert auto.tick() == "claude first T-002" and status(dbp, second) == "review"
    assert status(dbp, first) == "todo" and [c["task"] for c in calls(tmp_path)] == ["T-001", "T-002"]


def test_several_auto_start_tasks_start_one_at_a_time_in_id_order(first_md, make, project, dbp, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "submit")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "pass")
    auto = make(reviewer_order=["claude"])
    first, second = new(auto, "codex"), new(auto, "codex")
    (auto.dir / "starts.json").write_text(json.dumps(dict(reversed(marks(auto).items()))), encoding="utf-8")  # 记录顺序不影响
    assert list(marks(auto)) == ["T-002", "T-001"]
    assert auto.tick() == "codex first T-001" and status(dbp, first) == "review" and status(dbp, second) == "todo"
    assert auto.tick() == "claude review T-001" and status(dbp, first) == "approve"
    assert auto.tick() is None and status(dbp, second) == "todo"  # T-001 还在途（等人确认）：T-002 等着
    finish(dbp, project, first)
    assert auto.tick() == "codex first T-002" and status(dbp, second) == "review"
    assert [(c["name"], c["task"]) for c in calls(tmp_path)] == [("codex", "T-001"), ("claude", "T-001"), ("codex", "T-002")]


# ---------- 工作区有未提交改动：先做改动所属的返工，不被编号小的自动开工任务堵住（T-095） ----------


def rework_behind_start(auto: Auto, project: Path, dbp: Path, wip: bool = True) -> tuple[int, int]:
    """编号小的 T-001 等着自动开工，编号大的 T-002 评审没通过、等返工；wip：T-002 有没有遗留的未提交改动。"""
    first, rework, git_ = new(auto, "claude"), nx.create_task(dbp, "返工任务", SPEC), Git(project)
    nx.claim(dbp, git_, "claude", rework)
    if wip:
        (project / "app.py").write_text("print('v2')\n", encoding="utf-8")
    nx.submit(dbp, git_, "claude", rework, "完成")
    nx.claim(dbp, git_, "codex", rework)
    nx.submit(dbp, git_, "codex", rework, "评审结论", verdict="fail", findings="必须修改")
    assert (first, rework) == (1, 2) and status(dbp, first) == status(dbp, rework) == "todo"
    assert nx.task_detail(dbp, rework)["task"]["has_wip"] == int(wip)
    return first, rework


def test_rework_with_leftover_changes_goes_before_smaller_auto_start(first_md, make, project, dbp, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    auto = make()
    first, rework = rework_behind_start(auto, project, dbp)
    assert auto.board_status()["dirty"] is True
    assert auto.tick() == "claude implement T-002" and status(dbp, first) == "todo"
    assert auto.tick() == "codex review T-002" and status(dbp, rework) == "approve"
    assert auto.tick() is None  # 等人确认 T-002
    finish(dbp, project, rework)
    assert auto.tick() == "claude first T-001" and status(dbp, first) == "review"
    assert [c["task"] for c in calls(tmp_path)] == ["T-002", "T-002", "T-001"]


def test_clean_tree_keeps_id_order(first_md, make, project, dbp, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    auto = make()
    rework_behind_start(auto, project, dbp, wip=False)
    assert auto.board_status()["dirty"] is False
    assert auto.tick() == "claude first T-001"


def test_human_changes_start_neither_task(first_md, make, project, dbp, tmp_path, monkeypatch):
    """改动是人留下的、不属于任何任务：第一次实现和返工都不启动，也不暂停、不计数；人清理之后照常按编号开工。"""
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    auto = make()
    first, rework = rework_behind_start(auto, project, dbp, wip=False)
    (project / "human.txt").write_text("人改到一半\n", encoding="utf-8")
    assert auto._job(auto._tasks(), auto.settings) is None  # 没有选中任何任务
    assert auto.tick() is None and auto.tick() is None and calls(tmp_path) == []
    st = auto.board_status()
    assert (st["enabled"], st["halt"], st["runs"], st["tasks"], st["dirty"]) == (True, "", 0, {}, True)
    assert status(dbp, first) == status(dbp, rework) == "todo"
    (project / "human.txt").unlink()
    assert auto.tick() == "claude first T-001"


def test_human_changes_hold_rework_alone_and_board_says_dirty(first_md, make, project, dbp, tmp_path):
    """只有返工任务时看板也要知道工作区有改动，卡片才能写明为什么没有接着做。"""
    auto = make()
    first, _ = rework_behind_start(auto, project, dbp, wip=False)
    starter.update(auto, first, {"auto_start": False})
    (project / "human.txt").write_text("人改到一半\n", encoding="utf-8")
    assert auto.tick() is None and calls(tmp_path) == [] and auto.board_status()["dirty"] is True


def test_paused_rework_does_not_let_first_implementation_start(first_md, make, project, dbp, tmp_path):
    """改动属于已暂停的返工：不做它，也不在它的改动上开工别的任务。"""
    auto = make()
    rework_behind_start(auto, project, dbp)
    auto._pause("T-002", "等待处理")
    assert auto.tick() is None and calls(tmp_path) == [] and set(auto.status()["tasks"]) == {"T-002"}


def test_changes_made_after_choosing_hold_the_launch(first_md, make, project, dbp, tmp_path, monkeypatch):
    auto = make()
    new(auto, "claude")
    choose = auto._job

    def edit(tasks, s):
        job = choose(tasks, s)
        (project / "human.txt").write_text("选好之后人改的\n", encoding="utf-8")
        return job
    monkeypatch.setattr(auto, "_job", edit)
    assert auto.tick() is None and calls(tmp_path) == [] and auto.status()["runs"] == 0


def test_protected_changes_still_halt_when_nothing_can_start(first_md, make, project, dbp, tmp_path):
    auto = make()
    new(auto, "claude")
    (project / ".claude" / "settings.json").write_text('{"x": 1}\n', encoding="utf-8")
    assert auto.tick() is None and calls(tmp_path) == []
    assert not auto.status()["enabled"] and ".claude/settings.json" in auto.status()["halt"]


def test_failed_dirty_check_counts_as_dirty(first_md, make, project, dbp, tmp_path, monkeypatch):
    """检查工作区失败按有改动处理：不启动第一次实现，也不因此关掉开关；有遗留改动的返工照常接着做。"""
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    auto = make()

    def broken():
        raise NexusError("git status 超过 30 秒未完成")
    monkeypatch.setattr(auto.git, "dirty", broken)
    new(auto, "claude")
    assert auto.tick() is None and calls(tmp_path) == []
    assert auto.status()["enabled"] and auto.status()["tasks"] == {}
    assert "30 秒" in auto.board_status()["start_error"]  # 看板写明检查失败的原因


def test_failed_dirty_check_still_continues_rework(first_md, make, project, dbp, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    auto = make()
    rework_behind_start(auto, project, dbp)

    def broken():
        raise NexusError("git status 失败")
    monkeypatch.setattr(auto.git, "dirty", broken)
    assert auto.tick() == "claude implement T-002" and status(dbp, 1) == "todo"


# ---------- 模板和记录文件 ----------


def test_missing_first_template_pauses_only_auto_start_tasks(make, project, dbp, tmp_path, monkeypatch):
    """项目里没有 .nexus/auto/first.md：开关照常打开，原有的评审不受影响，只有要自动开工的任务暂停并写明原因。"""
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    auto = make()
    tid = new(auto, "claude")
    assert auto.tick() is None and calls(tmp_path) == []
    assert auto.status()["tasks"]["T-001"]["paused"] == starter.NO_TEMPLATE and status(dbp, tid) == "todo"
    to_review(dbp, project)
    assert auto.tick() == "codex review T-002" and status(dbp, 2) == "approve"


def test_first_template_without_task_variable_refuses_to_enable(project, dbp, nexus_data):
    (project / ".nexus" / "auto" / "first.md").write_text("没有任务编号的模板\n", encoding="utf-8")
    commit_all(project, "bad first template")
    auto = Auto(project, dbp, nexus_data, interval=None)
    with pytest.raises(NexusError, match="first.md"):
        auto.enable(True)
    auto.close()


@pytest.mark.parametrize("content", ["{broken", "[]", '{"T-001": {"agent": "agy", "created_at": "x"}}',
                                     '{"T-001": {"agent": "claude"}}', '{"x": {"agent": "claude", "created_at": "x"}}', b"\xff\xfe"])
def test_bad_marks_file_halts_instead_of_ignoring(first_md, make, dbp, tmp_path, monkeypatch, content):
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    auto = make()
    new(auto, "claude")
    path = auto.dir / "starts.json"
    path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
    assert auto.tick() is None and calls(tmp_path) == []
    st = auto.status()
    assert st["enabled"] is False and "自动开工记录" in st["halt"] and "不会当作没有标记" in st["halt"]
    with pytest.raises(NexusError, match="自动开工记录"):
        new(auto, "claude")  # 勾选的新建被拒绝，什么都没建
    assert new(auto, "claude", auto_start=False) == 2  # 不勾选的新建不受影响
    assert path.read_bytes() == (content if isinstance(content, bytes) else content.encode("utf-8"))
    path.unlink()  # 人确认不要了：删掉再打开开关
    auto.enable(True)
    assert auto.tick() is None and calls(tmp_path) == []  # 标记没了：T-001 不再自动开工


@pytest.mark.parametrize("key,change", [
    ("T-001", {"created_at": ""}),  # 评审复现：T-001 的创建时间为空，T-002 的记录完全正确
    ("T-001", {"created_at": "   "}), ("T-001", {"created_at": None}), ("T-001", {"created_at": 0}),
    ("T-001", {"created_at": "2026-12-07 13:24:27"}), ("T-001", {"created_at": "2026-12-07T13:24:27Z"}),
    ("T-001", {"created_at": "2026-12-07T13:24:27+08:00"}), ("T-001", {"created_at": "2026-12-07T13:24:27.5+00:00"}),
    ("T-001", {"created_at": "2026-02-30T13:24:27+00:00"}), ("T-001", {"created_at": "２０２６-12-07T13:24:27+00:00"}),
    ("T-001", {"hash": ""}), ("T-001", {"hash": None}), ("T-001", {"hash": "A" * 64}), ("T-001", {"hash": "0" * 63}),
    ("T-001", {"hash": "g" * 64}), ("T-001", {"agent": "agy"}), ("T-001", {"agent": ["claude"]}), ("T-001", {"note": "多出来的一项"}),
    ("T-0001", {}), ("T-000", {}), ("t-001", {}), ("T-1", {}), ("T-001 ", {}), ("T-１２３", {}),
])
def test_one_bad_record_halts_everything_instead_of_skipping_it(first_md, make, dbp, tmp_path, monkeypatch, key, change):
    """starts.json 的每条记录都严格校验（任务号格式、非空且符合任务库时间格式的创建时间、哈希格式、实现方、字段）。有一条不合格就整体
    停下（关开关、写明原因）：不当作没有标记，也不跳过这一条去开工记录正确的 T-002。人改好之后再打开开关，照常按编号开工。"""
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    auto = make()
    new(auto, "claude"), new(auto, "claude")
    good, path = marks(auto), auto.dir / "starts.json"
    content = json.dumps({key: {**good["T-001"], **change}, "T-002": good["T-002"]}, ensure_ascii=False)
    path.write_text(content, encoding="utf-8")
    assert auto.tick() is None and auto.tick() is None and calls(tmp_path) == [] and status(dbp, 1) == status(dbp, 2) == "todo"
    st = auto.status()
    assert st["enabled"] is False and "自动开工记录" in st["halt"] and "不会当作没有标记" in st["halt"] and "不会跳过" in st["halt"]
    assert key in st["halt"]  # 写明是哪一条
    with pytest.raises(NexusError, match="自动开工记录"):
        new(auto, "claude")  # 勾选的新建同样被拒绝，什么都没建、没写
    assert path.read_text(encoding="utf-8") == content and nx.task_detail(dbp, 2)["task"]["id"] == 2
    with pytest.raises(NexusError):
        nx.task_detail(dbp, 3)
    path.write_text(json.dumps(good), encoding="utf-8")  # 人改好记录，再打开开关
    auto.enable(True)
    assert auto.tick() == "claude first T-001" and status(dbp, 1) == "review" and status(dbp, 2) == "todo"


@pytest.mark.parametrize("case,key", [
    ("task", "T-001"),  # 评审复现：同一任务号两次，前面一条创建时间为空（不合格）、后面一条合格
    ("field", "created_at"),  # 评审复现：同一记录里 created_at 两次，前面为空、后面合格
    ("same_task", "T-001"), ("same_field", "agent"),  # 两个值都合格、完全相同也一样
    ("other_task", "T-002"),  # 重复的是 T-002：记录正确、没有重复的 T-001 也不开工
    ("deep", "x"),  # 更深一层的对象里重复
])
def test_duplicate_keys_halt_everything_instead_of_taking_the_last(first_md, make, dbp, tmp_path, monkeypatch, case, key):
    """json 默认取重复键的后一个值，前面不合格的记录或字段会被后面合格的盖掉，逐条校验看不到。所以 starts.json 任何一层出现重复的键
    都是内容异常：整体停下（关开关、写明是哪个键），不取后一个值，也不跳过它去开工别的任务。人改好之后再打开开关，照常按编号开工。"""
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    auto = make()
    new(auto, "claude"), new(auto, "claude")
    good, path = marks(auto), auto.dir / "starts.json"
    one, two = (json.dumps(good[k], ensure_ascii=False) for k in ("T-001", "T-002"))
    empty = json.dumps({**good["T-001"], "created_at": ""})
    content = {
        "task": f'{{"T-001": {empty}, "T-001": {one}, "T-002": {two}}}',
        "field": f'{{"T-001": {{"created_at": "", {one[1:]}, "T-002": {two}}}',
        "same_task": f'{{"T-001": {one}, "T-001": {one}, "T-002": {two}}}',
        "same_field": f'{{"T-001": {{"agent": "claude", {one[1:]}, "T-002": {two}}}',
        "other_task": f'{{"T-001": {one}, "T-002": {two}, "T-002": {two}}}',
        "deep": f'{{"T-001": {{"agent": {{"x": 1, "x": 2}}, {one[1:]}, "T-002": {two}}}',
    }[case]
    path.write_text(content, encoding="utf-8")
    assert auto.tick() is None and auto.tick() is None and calls(tmp_path) == [] and status(dbp, 1) == status(dbp, 2) == "todo"
    st = auto.status()
    assert st["enabled"] is False and "自动开工记录" in st["halt"] and "不会当作没有标记" in st["halt"] and "不会跳过" in st["halt"]
    assert f"有重复的键 {key!r}" in st["halt"] and "不取后一个值" in st["halt"]  # 写明是哪个键
    with pytest.raises(NexusError, match="重复的键"):
        new(auto, "claude")  # 勾选的新建同样被拒绝，什么都没建、没写
    assert path.read_text(encoding="utf-8") == content
    with pytest.raises(NexusError):
        nx.task_detail(dbp, 3)
    path.write_text(json.dumps(good), encoding="utf-8")  # 人改好记录，再打开开关
    auto.enable(True)
    assert auto.tick() == "claude first T-001" and status(dbp, 1) == "review" and status(dbp, 2) == "todo"


@pytest.mark.parametrize("dup", [False, True], ids=["valid", "dup_at_end"])
def test_reading_50000_records_takes_under_a_second(tmp_path, dup):
    """重复键检查是单遍的：5 万条合法记录（约 7 MiB）1 秒内读完并全部接受；重复的键放在最后（最坏情况）时，同样在 1 秒内发现并整体
    停下。读取在 auto.cond 内进行，期间看板状态查询和「立即停止」都在等同一把锁，耗时不能随记录数的平方增长。
    按这个线程用掉的 CPU 时间算（T-149）：机器忙的时候，排队等 CPU、等磁盘的时间不算进来。"""
    rec = {"agent": "claude", "created_at": "2026-12-08T11:34:57+00:00", "hash": "0" * 64}
    good = {nx.fmt_id(i): rec for i in range(1, 50_001)}
    text = json.dumps(good, indent=1)
    if dup:
        text = text[:-1] + f', "T-001": {json.dumps(rec)}}}'  # 最后再写一次 T-001
    (tmp_path / "starts.json").write_text(text, encoding="utf-8")
    halts: list[str] = []
    began = time.thread_time()
    got = starter.load(SimpleNamespace(dir=tmp_path, _off=halts.append))  # load() 只用到 auto.dir 和 auto._off
    elapsed = time.thread_time() - began
    assert elapsed < READ_SEC, f"读取 5 万条记录用了 {elapsed:.2f} 秒 CPU 时间"
    if dup:
        assert got is None and len(halts) == 1 and "有重复的键 'T-001'" in halts[0]
    else:
        assert got == good and halts == []


READ_SEC = 1.0  # 上面这条的上限，CPU 时间


def test_cpu_time_catches_quadratic_checks_but_not_waiting():
    """上面这条的依据：等待（睡眠、别的线程占着 CPU）几乎不算时间；逐个比较的写法（随记录数的平方增长）查同样的 5 万个键，一定超过上限。"""
    began, wall = time.thread_time(), time.perf_counter()
    time.sleep(1.2)
    assert time.perf_counter() - wall > READ_SEC and time.thread_time() - began < READ_SEC / 4
    began, seen = time.thread_time(), []
    for key in map(nx.fmt_id, range(1, 50_001)):
        if key in seen or time.thread_time() - began > READ_SEC:  # 一超过就停，不用等它跑完
            break
        seen.append(key)
    assert 1000 < len(seen) < 45_000 and time.thread_time() - began > READ_SEC


# ---------- 看板接口：实现方只能是 Claude / Codex；Host / Origin；GET 无副作用 ----------

GOOD = {"title": "接口新建", "spec": "规格", "implementer": "claude", "auto_start": True}


@pytest.fixture
def start_board(tmp_path, dbp, monkeypatch):
    project = empty_repo(tmp_path / "demo")
    monkeypatch.setattr(web.auto_routes, "Auto", lambda *args: Auto(*args, interval=None))
    app = web.create_app(nx_config.Config(project=project, db=dbp, agent=None, stale_min=45, web_port=8765))
    with board(app) as c:
        yield app.state.auto, c
    app.state.auto.close()


def test_start_card_update_and_cancel(start_board, dbp):
    auto, c = start_board
    tid = nx.create_task(dbp, TITLE, SPEC)
    url = "/api/auto/tasks/T-001/start"
    st = c.get("/api/auto/state").json()
    assert not st["enabled"] and st["starts"] == {"T-001": None} and st["start_error"] == "未配置自动流转"
    for bad in ([], {}, {"auto_start": 1}, {"auto_start": True}, {"auto_start": True, "implementer": "agy"}):
        assert c.post(url, json=bad).status_code == 400
    body = {"auto_start": True, "implementer": "codex"}
    assert c.post(url, json=body, headers={"Origin": "http://evil.example"}).status_code == 403
    assert not marks(auto)
    assert c.post(url, json=body).status_code == 200
    assert marks(auto)["T-001"] == {"agent": "codex", "hash": sha(TITLE, SPEC),
                                    "created_at": nx.task_detail(dbp, tid)["task"]["created_at"]}
    new(auto, "claude")
    assert c.get("/api/auto/state").json()["starts"] == {"T-001": "codex", "T-002": "claude"}
    assert c.post(url, json={"auto_start": False}).status_code == 200
    assert set(marks(auto)) == {"T-002"} and status(dbp, tid) == "todo"
    nx.block(dbp, auto.git, tid, "人工阻塞")
    assert c.post(url, json=body).status_code == 400
    nx.unblock(dbp, tid)
    assert c.post(url, json=body).status_code == 400
    assert c.get("/api/auto/state").json()["starts"] == {"T-002": "claude"}


def test_start_card_bad_records_read_only_and_owner_lock(start_board, dbp, nexus_data):
    auto, c = start_board
    tid = new(auto)
    other = Auto(auto.project, dbp, nexus_data, interval=None)
    try:
        with pytest.raises(NexusError, match="另一个看板"):
            starter.update(other, tid, {"auto_start": False})
    finally:
        other.close()
    path = auto.dir / "starts.json"
    path.write_text("{bad", encoding="utf-8")
    before = auto.switch
    assert "自动开工记录" in c.get("/api/auto/state").json()["start_error"]
    assert auto.switch == before and not auto.halt
    assert c.post("/api/auto/tasks/1/start", json={"auto_start": False}).status_code == 400
    assert path.read_text(encoding="utf-8") == "{bad" and auto.halt.startswith("自动开工记录 ")


def test_start_card_limit_dirty_and_pause(start_board, dbp, tmp_path, monkeypatch):
    auto, c = start_board
    attach(auto.project, 8766)
    new(auto, "codex")
    assert "至少一个 commit" in c.post("/api/auto/on").json()["error"]  # 接入文件还没提交：不读工作区里的（T-099）
    for key, value in (("user.name", "Nexus Test"), ("user.email", "nexus-test@example.invalid"), ("commit.gpgsign", "false")):
        git(auto.project, "config", key, value)
    commit_all(auto.project, "attach")
    (auto.project / "work.txt").write_text("x", encoding="utf-8")
    assert c.post("/api/auto/on").json()["enabled"]
    until = "2099-01-01T00:00:00+00:00"
    nx.set_agent_limit(dbp, "codex", until, "人工限流")
    st = c.get("/api/auto/state").json()
    assert st["candidates"] == {"T-001": ["codex"]} and st["dirty"]
    assert [(a, v["until"], v["auto"]) for a, v in st["limited"].items()] == [("codex", until, False)]
    nx.set_agent_limit(dbp, "codex", None, None)
    # 单独检查普通未提交改动，受保护路径在接入并提交的集成测试中检查。
    monkeypatch.setattr(auto, "_guard", lambda *args: "head")
    assert auto.tick() is None and calls(tmp_path) == [] and auto.status()["runs"] == 0
    auto._pause("T-001", "等待处理")
    assert c.get("/api/auto/state").json()["tasks"]["T-001"]["paused"] == "等待处理"


def test_attached_repo_implements_and_reviews_without_model_names(repo, dbp, nexus_data, tmp_path, monkeypatch):
    """T-155 验收 2：新接入的项目，启动命令里没有模型名，实现、评审、返工都能走完；记录里写实际的模型，读不到的写「默认模型」。"""
    attach(repo, 8766)
    commit_all(repo, "attach")
    monkeypatch.setenv("FAKE_AUTO_DB", str(dbp))
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    monkeypatch.setenv("FAKE_AUTO_MODEL", "real-model")
    auto = Auto(repo, dbp, nexus_data, interval=None)
    try:
        assert auto.enable(True)["enabled"]
        tid = new(auto, "claude")
        assert [auto.tick() for _ in range(3)] == ["claude first T-001", "codex review T-001", "claude implement T-001"]
        monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
        assert auto.tick() == "codex review T-001" and status(dbp, tid) == "approve"
        assert len(calls(tmp_path)) == 4 and not any(a == "-m" or a.startswith("--model") for c in calls(tmp_path) for a in c["args"])
        assert auto.board_status()["tasks"]["T-001"]["calls"] == {
            f"{n}-{agent}.log": [f"会员登录 · {model}"] for n, agent, model in
            ((1, "claude", "模型 real-model"), (1, "codex", "默认模型"), (2, "claude", "模型 real-model"), (2, "codex", "默认模型"))}
    finally:
        auto.close()


def test_attached_repo_starts_after_commit_and_restart_defaults_off(repo, dbp, nexus_data, tmp_path, monkeypatch):
    from nexus.chat import config as chat_config

    attach(repo, 8766)
    commit_all(repo, "attach")
    chat_config.load(repo)  # 首次启动看板不能再产生新的受保护文件
    monkeypatch.setenv("FAKE_AUTO_DB", str(dbp))
    monkeypatch.setenv("FAKE_AUTO_CODEX", "submit")
    auto = Auto(repo, dbp, nexus_data, interval=None)
    try:
        tid = new(auto, auto_start=False)
        starter.update(auto, tid, {"auto_start": True, "implementer": "codex"})
        assert auto.enable(True)["enabled"]
        choose = auto._job
        def cancel(tasks, settings):
            job = choose(tasks, settings)
            starter.update(auto, tid, {"auto_start": False})
            return job
        with monkeypatch.context() as m:
            m.setattr(auto, "_job", cancel)
            assert auto.tick() is None and not calls(tmp_path)
        assert auto.tick() is None
        starter.update(auto, tid, {"auto_start": True, "implementer": "codex"})
        assert auto.tick() == "codex first T-001" and status(dbp, tid) == "review"
        assert "--model" not in calls(tmp_path)[0]["args"]  # 新接入的项目不写模型名（T-155）
        with pytest.raises(NexusError, match="待领取"):
            starter.update(auto, tid, {"auto_start": False})
        nx.claim(dbp, auto.git, "claude", tid)
        nx.submit(dbp, auto.git, "claude", tid, "返工", verdict="fail", findings="修改实现")
        assert status(dbp, tid) == "todo" and not auto.board_status()["starts"]
        with pytest.raises(NexusError, match="待领取"):
            starter.update(auto, tid, {"auto_start": True, "implementer": "codex"})
    finally:
        auto.close()
    restarted = Auto(repo, dbp, nexus_data, interval=None)
    try:
        assert not restarted.board_status()["enabled"] and restarted.tick() is None
    finally:
        restarted.close()


@pytest.mark.parametrize("change", [
    {"implementer": "agy"}, {"implementer": "agy", "auto_start": False}, {"implementer": "antigravity"},
    {"implementer": "Claude"}, {"implementer": "gemini"}, {"implementer": ""}, {"implementer": None}, {"implementer": ["claude"]},
    {"implementer": "claude "}, {"auto_start": "true"}, {"auto_start": 1}, {"auto_start": None},
    {"title": 1}, {"title": ""}, {"spec": "   "}, {"title": None, "auto_start": False},
])
def test_create_endpoint_rejects_bad_values_and_creates_nothing(app_client, change):
    app, c = app_client
    r = c.post("/api/auto/tasks", json={**GOOD, **change})
    assert r.status_code == 400, r.text
    assert c.get("/api/state").json()["tasks"] == [] and not (app.state.auto.dir / "starts.json").exists()


@pytest.mark.parametrize("missing", ["implementer", "auto_start", "title"])
def test_create_endpoint_rejects_missing_fields_and_non_objects(app_client, missing):
    app, c = app_client
    assert c.post("/api/auto/tasks", json={k: v for k, v in GOOD.items() if k != missing}).status_code == 400
    assert c.post("/api/auto/tasks", json=[GOOD]).status_code == 400
    assert c.get("/api/state").json()["tasks"] == [] and not (app.state.auto.dir / "starts.json").exists()


def test_create_endpoint_creates_marks_and_get_has_no_side_effects(app_client, dbp):
    app, c = app_client
    auto = app.state.auto
    r = c.post("/api/auto/tasks", json={**GOOD, "implementer": "codex"})
    assert r.status_code == 200 and r.json() == {"id": 1, "key": "T-001", "implementer": "codex", "auto_start": True}
    r = c.post("/api/auto/tasks", json={**GOOD, "auto_start": False})
    assert r.status_code == 200 and r.json() == {"id": 2, "key": "T-002", "implementer": "claude", "auto_start": False}
    assert marks(auto) == {"T-001": {"agent": "codex", "created_at": nx.task_detail(dbp, 1)["task"]["created_at"], "hash": sha("接口新建", "规格")}}
    tasks = c.get("/api/state").json()["tasks"]
    assert [(t["key"], t["status"], t["title"], t["implementers"]) for t in tasks] == [("T-001", "todo", "接口新建", ""),
                                                                                       ("T-002", "todo", "接口新建", "")]
    before = snapshot(auto.dir)
    for _ in range(3):
        assert c.get("/api/auto/state").status_code == 200 and c.get("/api/state").status_code == 200
    assert snapshot(auto.dir) == before  # GET 没有副作用


def test_create_endpoint_checks_host_and_origin(app_client):
    app, c = app_client
    good = "http://127.0.0.1:8765"
    for kw in ({"base_url": good}, {"base_url": good, "headers": {"Origin": "http://evil.example"}},
               {"base_url": "http://evil.example:8765", "headers": {"Origin": good}}):  # 没有 Origin、其他网页、DNS 重绑定
        # 不进 with：TestClient 的 with 会走看板的关闭流程（释放锁），这里要让原来的看板一直持有锁
        for body in (GOOD, {**GOOD, "auto_start": False}):
            assert TestClient(app, **kw).post("/api/auto/tasks", json=body).status_code == 403
    assert c.get("/api/state").json()["tasks"] == [] and not (app.state.auto.dir / "starts.json").exists()


def test_other_board_instance_cannot_create_auto_start_tasks(app_client, project, dbp):
    other = web.create_app(nx_config.Config(project=project, db=dbp, agent=None, stale_min=45, web_port=8766))
    with board(other, 8766) as c:
        r = c.post("/api/auto/tasks", json=GOOD)
        assert r.status_code == 400 and "另一个看板实例正在负责自动流转" in r.json()["error"]
        assert c.get("/api/state").json()["tasks"] == []
        assert c.post("/api/auto/tasks", json={**GOOD, "auto_start": False}).status_code == 200  # 不勾选照常新建
    other.state.auto.close()
    assert not (app_client[0].state.auto.dir / "starts.json").exists()


# ---------- 页面表单 ----------


def test_page_form_has_implementer_and_unchecked_auto_start():
    form = PAGE[PAGE.index('<form id="newtask" '):]
    form = form[:form.index("</form>")]
    select = form[form.index('<select id="nt-impl">'):form.index("</select>")]
    assert re.findall(r'<option value="([^"]*)">([^<]*)</option>', select) == [("claude", "Claude"), ("codex", "Codex")]
    assert '<option value="agy" disabled>Antigravity（待安全重测）</option>' in select
    assert '<select id="nt-reviewer">' in form
    box = re.search(r"<input [^>]*id=\"nt-auto\"[^>]*>", form).group(0)
    assert 'type="checkbox"' in box and "checked" not in box and "创建后自动开工" in form  # 默认不勾
    submit = SCRIPT[SCRIPT.index('$("newtask").addEventListener("submit"'):]
    assert 'api("/api/auto/tasks", newTaskBody())' in submit[:submit.index("\n});")]
    assert 'first: "第一次实现"' in SCRIPT


@pytest.mark.skipif(NODE is None, reason="需要 node 才能直接运行页面脚本里的函数")
def test_page_sends_implementer_and_auto_start(app_client, tmp_path):
    """直接运行页面里的 newTaskBody（假表单），再把它组出的请求体原样发给真实看板。"""
    app, c = app_client
    harness = r"""
const ids = { "nt-title": { value: "页面新建" }, "nt-spec": { value: "规格" }, "nt-impl": { value: "codex" },
              "nt-reviewer": { value: "auto" }, "nt-auto": { checked: false } };
const $ = (id) => ids[id];
const plain = newTaskBody();
ids["nt-auto"].checked = true;
console.log(JSON.stringify([plain, newTaskBody()]));
"""
    script = tmp_path / "form.js"
    script.write_text(js_function("newTaskBody") + harness, encoding="utf-8")
    out = subprocess.run([NODE, str(script)], capture_output=True, timeout=60)
    assert out.returncode == 0, out.stderr.decode("utf-8", "replace")
    plain, checked = json.loads(out.stdout)
    assert plain == {"title": "页面新建", "spec": "规格", "implementer": "codex", "reviewer": "auto", "auto_start": False}
    assert checked == {**plain, "auto_start": True}
    assert c.post("/api/auto/tasks", json=plain).json()["key"] == "T-001"
    assert c.post("/api/auto/tasks", json=checked).json()["key"] == "T-002"
    assert set(marks(app.state.auto)) == {"T-002"}


# ---------- 群聊导入时勾选自动开工（H6b） ----------

CHAIN = """T1：建表
范围：数据层
验收标准：测试通过
依赖：无
建议实现者：Codex

T2：接口
范围：服务端
验收标准：返回列表
依赖：T1"""


@pytest.fixture
def import_board(first_md, make, project, dbp, monkeypatch):
    """真实看板（群聊、导入接口），自动流转换成不起后台线程的 Auto：测试自己调用 tick()。"""
    auto = make()
    monkeypatch.setattr(web.auto_routes, "mount", lambda *args: auto)
    app = web.create_app(nx_config.Config(project=project, db=dbp, agent=None, stale_min=45, web_port=8765))
    git(project, "add", ".nexus/chat.toml")  # 看板启动时生成的群聊配置也是受保护路径：先提交
    git(project, "commit", "-q", "--no-verify", "-m", "chat config")
    with board(app) as c:
        yield auto, c, app.state.chat.get("main")


def import_plan(c, run, text: str = CHAIN, **options):
    msg = run.store.append("codex", text)
    url = f"/api/chat/messages/{msg['id']}"
    token = c.get(url + "/plan").json()["token"]
    return c.post(url + "/import", json={"confirmed": True, "token": token, **options}), msg


def test_import_with_auto_start_runs_chain_with_chosen_implementer(import_board, dbp, project, tmp_path, monkeypatch):
    """勾选并选 Codex：T1 由 Codex 自动做第一次实现；T1 完成后 T2 的事件是 unlock（不是人工的 unblock），接着由 Codex 自动开工。"""
    monkeypatch.setenv("FAKE_AUTO_CODEX", "submit")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "pass")
    auto, c, run = import_board
    r, msg = import_plan(c, run, implementer="codex", auto_start=True)
    assert r.status_code == 200, r.text
    assert r.json()["ids"] == {"T1": "T-001", "T2": "T-002"}
    spec = nx.task_detail(dbp, 2)["task"]["spec"]
    assert spec.endswith(f"\n来源：main#{msg['id']}")
    assert {k: v["agent"] for k, v in marks(auto).items()} == {"T-001": "codex", "T-002": "codex"}
    assert marks(auto)["T-002"]["hash"] == sha("接口", spec)
    assert auto.tick() == "codex first T-001" and status(dbp, 1) == "review"
    assert auto.tick() == "claude review T-001" and status(dbp, 1) == "approve"
    assert status(dbp, 2) == "blocked"
    finish(dbp, project, 1)
    event = nx.task_detail(dbp, 2)["events"][-1]
    assert (event["action"], event["to_status"], event["detail"]) == ("unlock", "todo", "前置任务完成，自动解锁：T-001")
    assert auto.tick() == "codex first T-002" and status(dbp, 2) == "review"
    assert [(x["name"], x["task"]) for x in calls(tmp_path)] == [("codex", "T-001"), ("claude", "T-001"), ("codex", "T-002")]


def test_import_without_auto_start_writes_no_marks(import_board, dbp, tmp_path):
    auto, c, run = import_board
    for options in ({}, {"implementer": "codex", "auto_start": False}):
        r, _ = import_plan(c, run, **options)
        assert r.status_code == 200, r.text
    assert len(nx.list_tasks(dbp, "", "all")) == 4 and not (auto.dir / "starts.json").exists()
    assert auto.tick() is None and calls(tmp_path) == []


def test_import_on_board_that_does_not_run_auto_is_rejected(app_client, project, dbp):
    """另一个看板实例负责自动流转：勾选导入整个拒绝，什么都不建。"""
    other = web.create_app(nx_config.Config(project=project, db=dbp, agent=None, stale_min=45, web_port=8766))
    with board(other, 8766) as c:
        r, _ = import_plan(c, other.state.chat.get("main"), implementer="claude", auto_start=True)
        assert r.status_code == 400 and "另一个看板实例正在负责自动流转" in r.json()["error"]
        assert nx.list_tasks(dbp, "", "all") == []
    other.state.auto.close()
    assert not (app_client[0].state.auto.dir / "starts.json").exists()


def test_marked_task_blocked_and_unblocked_by_hand_is_not_started(first_md, make, dbp, project, tmp_path):
    auto = make()
    tid = new(auto, "codex")
    nx.block(dbp, Git(project), tid, "先等等")
    nx.unblock(dbp, tid)
    assert nx.task_detail(dbp, tid)["events"][-1]["action"] == "unblock"
    assert auto.tick() is None and calls(tmp_path) == [] and status(dbp, tid) == "todo"


# ---------- 行数预算 ----------


def test_code_budget():
    """行数预算见 CONFIRMED.md「额度看板」「额度查询修复」「自动测试」「界面调整」「审计高危修复」「任务分支准备」「任务独立目录 G3」「任务独立目录 G4」「任务独立目录 G4 收尾」「同步目标分支 G5」「G5 预算调整」「T-114 预算」「沙箱隔离」「收尾小修」「用 API 接入模型」「安装和首次使用向导」「英文界面」；security.py 见「会话凭据」。"""
    lines = lambda name: len((ROOT / "nexus" / "auto" / name).read_text(encoding="utf-8").splitlines())  # noqa: E731
    assert lines("starter.py") <= 215 and lines("scheduler.py") <= 805
    assert lines("usage.py") <= 290
    assert sum(lines(p.name) for p in (ROOT / "nexus" / "auto").glob("*.py")  # quota.py、restart.py 单独计算（test_quota.py、test_restart.py）
               if p.name not in ("starter.py", "notify.py", "quota.py", "restart.py", "globals.py", "usage.py", "checks.py", "health.py")) <= 885
    assert lines("../flow.py") <= 165  # 流程配置和规则来源（T-099）单独计算
    assert lines("checks.py") <= 370 and lines("../shots.py") <= 160  # 全量测试（T-068）、页面截图（T-089）单独计算
    assert lines("health.py") <= 180  # 体检（T-102，「任务独立目录 G3」「沙箱隔离」）单独计算
    assert lines("../security.py") <= 165  # 安全页（T-049，「会话凭据」）单独计算
    assert lines("globals.py") <= 190  # CONFIRMED.md「H3 补充」「同一个 AI 同时做两个项目」：globals.py 单独计算
