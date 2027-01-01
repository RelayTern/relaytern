"""T-031 额度用完后自动等待恢复再继续，调用出错时发提醒（nexus/auto/quota.py）。

沿用 test_auto.py 的假 CLI（claude / codex / agy 换成 python fake_auto_cli.py）和 test_notify.py 的假 gh：测试绝不会启动真实的
CLI、调用 gh 或访问网络。
额度用完的样本 SAMPLE：Claude CLI JSON 结果里与错误相关的全部字段，字段已由人与真实日志核对（T-030 的 1-claude.log，
见 .nexus/CONFIRMED.md 2026-12-12），只保留这些字段，不含其他内容。
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from nexus import claims, db as nx
from nexus.auto import notify, quota
from nexus.gitops import Git

from .test_auto import ROOT, calls, fake_clis, make, project, status, to_review  # noqa: F401
from .test_auto_start import first_md, new  # noqa: F401
from .test_notify import REPO, body, fake_gh, gh_calls, notifier, notify_toml, opened, requests  # noqa: F401

SAMPLE = {"type": "result", "subtype": "success", "is_error": True, "api_error_status": 429,  # 字段已由人与真实日志核对
          "api_error_type": "rate_limit_error", "api_error": "usage_limit_reached", "api_error_origin": "first_party",
          "terminal_reason": "api_error", "result": "You've hit your 5-hour limit · resets 12am (America/New_York)"}
NY, LA, SH = "America/New_York", "America/Los_Angeles", "Asia/Shanghai"
NOW = datetime(2026, 12, 12, 15, 0, tzinfo=timezone.utc)  # 纽约 10:00，上海 23:00


def at(zone: str, *when: int) -> datetime:
    """zone 时区的钟点。Windows 上要装 tzdata（pyproject.toml 的依赖），否则这里报 ZoneInfoNotFoundError。"""
    return datetime(*when, tzinfo=ZoneInfo(zone))


def out(**change) -> str:
    return json.dumps({**SAMPLE, **change}, ensure_ascii=False)


@pytest.fixture
def quota_out(monkeypatch):
    """假 claude 的 quota 行为输出的就是这份样本。"""
    monkeypatch.setenv("FAKE_AUTO_QUOTA", out())


def restore(dbp) -> None:
    """到了恢复时间：限流时间改成刚刚过去（备注不变，仍是 Nexus 自动标记的）。"""
    nx.set_agent_limit(dbp, "claude", (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(timespec="seconds"), quota.MEMO)


# ---------- 识别和解析恢复时间 ----------


@pytest.mark.parametrize("text,expect", [
    (SAMPLE["result"], (NY, 2026, 12, 13, 0, 0)),  # 纽约当天 0 点已过：下一个 0 点
    ("You've hit your 5-hour limit · resets 11am (America/New_York)", (NY, 2026, 12, 12, 11, 0)),
    ("You've hit your 5-hour limit · resets 10am (America/New_York)", (NY, 2026, 12, 13, 10, 0)),  # 正好是现在：下一次
    ("You've hit your 5-hour limit · resets 4:30pm (Asia/Shanghai)", (SH, 2026, 12, 13, 16, 30)),
    ("You've hit your weekly limit · resets Dec 15, 5pm (America/Los_Angeles)", (LA, 2026, 12, 15, 17, 0))])
def test_detect_parses_reset_time_in_given_zone(text, expect):
    found = quota.detect("claude", out(result=text), NOW)
    assert found == at(*expect) and found.utcoffset() is not None


def test_detect_reset_date_in_next_year():
    """跨年：12 月 30 日（纽约 10:00）看到「resets Jan 2」是明年 1 月 2 日，离现在不到 8 天，有效（每周额度最多 7 天后恢复）。"""
    now = datetime(2026, 12, 30, 15, 0, tzinfo=timezone.utc)
    found = quota.detect("claude", out(result="You've hit your weekly limit · resets Jan 2 at 9am (America/New_York)"), now)
    assert found == at(NY, 2027, 1, 2, 9, 0)
    assert quota.detect("claude", out(result="resets Jan 9 at 9am (America/New_York)"), now) == now + timedelta(hours=5)  # 超过 8 天


def test_detect_reads_last_result_among_lines():
    lines = "\n".join([json.dumps({"type": "system", "subtype": "init"}), out()])
    assert quota.detect("claude", lines, NOW) == at(NY, 2026, 12, 13, 0, 0)


@pytest.mark.parametrize("text", ["You've hit your 5-hour limit", "resets 12am (Mars/Olympus_Mons)", "resets 13pm (America/New_York)",
                                  "resets Feb 30, 5pm (America/New_York)", "resets Dec 25, 5pm (America/New_York)", ""])
def test_quota_without_usable_time_waits_five_hours(text):
    """确认是额度用完，但解析不出时间（没有、时区不认识、钟点或日期不存在、离现在超过 8 天）：按 5 小时后处理。"""
    assert quota.detect("claude", out(result=text), NOW) == NOW + timedelta(hours=5)


@pytest.mark.parametrize("agent,stdout", [
    ("claude", out(is_error=False)), ("claude", out(api_error_status=500)), ("claude", out(api_error_status="429")),
    ("claude", out(api_error="overloaded_error")), ("claude", json.dumps({"type": "result", "result": SAMPLE["result"]})),
    ("claude", SAMPLE["result"]), ("claude", ""), ("claude", "[1, 2]"), ("codex", out()), ("agy", out())])
def test_other_output_is_not_quota(agent, stdout):
    """只认 Claude CLI 自己写的三个字段：agent 在回复里写出同样的句子不算；Codex、Antigravity 还没有样本，不识别。"""
    assert quota.detect(agent, stdout, NOW) is None


# ---------- 识别到之后：标记限流、释放卡住的任务、恢复前不调起、恢复后自动继续 ----------


def test_stuck_rework_is_released_waits_and_continues_after_reset(make, project, dbp, tmp_path, monkeypatch, quota_out):
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "claim+quota")
    auto = make()
    tid = to_review(dbp, project)
    assert auto.tick() == "codex review T-001" and auto.tick() == "claude implement T-001"
    task = nx.task_detail(dbp, tid)
    assert (task["task"]["status"], task["task"]["owner"], task["task"]["has_wip"]) == ("todo", None, 1)  # 释放回待领取
    assert (task["events"][-1]["actor"], task["events"][-1]["action"], task["events"][-1]["detail"]) == ("human", "handoff", quota.RELEASE)
    assert "claude 做到一半" in (project / "app.py").read_text(encoding="utf-8")  # 工作区改动保留
    until = datetime.fromisoformat(nx.active_limit_until(dbp, "claude"))
    assert until > datetime.now(timezone.utc) and set(quota.active(dbp)) == {"claude"}
    t = next(x for x in auto._tasks() if x["id"] == tid)
    assert t["rework"] == 0  # 仍是返工中，自动释放不算交还
    assert (auto.status()["tasks"]["T-001"]["paused"], auto.status()["tasks"]["T-001"]["rounds"]) == ("", 1)  # 不计入轮数
    assert json.loads((auto.dir / "state.json").read_text(encoding="utf-8"))["quota"] == {"T-001": 1}  # 只计等待次数
    for _ in range(3):  # 恢复前不调起，也不暂停
        assert auto.tick() is None
    assert len(calls(tmp_path)) == 2 and auto.status()["tasks"]["T-001"]["paused"] == "" and auto.enabled
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    restore(dbp)  # 到了恢复时间：不用人点「继续」
    assert auto.tick() == "claude implement T-001" and status(dbp, tid) == "review"
    assert all("自动第 2 轮" in c["prompt"] for c in calls(tmp_path)[1:]) and quota.active(dbp) == {}  # 重来的还是同一轮


def test_first_implementation_hit_by_quota_starts_again_after_reset(first_md, make, dbp, tmp_path, monkeypatch, quota_out):
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "claim+quota")
    auto = make()
    tid = new(auto, "claude")
    assert auto.tick() == "claude first T-001" and status(dbp, tid) == "todo"
    assert auto.tick() is None and len(calls(tmp_path)) == 1 and auto.status()["tasks"]["T-001"]["paused"] == ""
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    restore(dbp)
    assert auto.tick() == "claude first T-001" and status(dbp, tid) == "review"


def test_more_than_three_waits_pause_until_human_resumes(make, project, dbp, tmp_path, monkeypatch, quota_out):
    """恢复后马上又额度用完：照样等待，只计等待次数、不计入轮数；同一任务第 4 次（超过 3 次）就暂停等人处理，「继续」后等待次数
    清零。用 CGM 的配置（max_rounds = 3）：轮数不被等待消耗，所以先到的是等待次数这道保护。"""
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "claim+quota")
    auto = make()
    tid = to_review(dbp, project)
    assert auto.settings.max_rounds == 3 and auto.tick() == "codex review T-001"
    for n in range(1, 5):
        assert auto.tick() == "claude implement T-001" and status(dbp, tid) == "todo"
        assert auto.tick() is None and auto.status()["tasks"]["T-001"]["paused"] == ("" if n <= 3 else quota.TOO_MANY), n
        restore(dbp)
    assert auto.tick() is None and len(calls(tmp_path)) == 5 and auto.status()["tasks"]["T-001"]["rounds"] == 1
    assert json.loads((auto.dir / "state.json").read_text(encoding="utf-8"))["quota"] == {"T-001": 4}
    auto.resume("T-001")
    assert json.loads((auto.dir / "state.json").read_text(encoding="utf-8"))["quota"] == {}
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    assert auto.tick() == "claude implement T-001" and status(dbp, tid) == "review"


def test_two_waits_after_failed_review_still_continue_with_three_rounds(make, project, dbp, tmp_path, monkeypatch, quota_out):
    """CGM 的配置（max_rounds = 3）：额度等待不计入轮数（CONFIRMED.md 2026-12-12）。评审 fail（第 1 轮）后连续两次额度用完，
    每次都只等待、不暂停，到恢复时间仍自动继续；接着的评审是第 2 轮。"""
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "claim+quota")
    auto = make()
    tid = to_review(dbp, project)
    assert auto.settings.max_rounds == 3 and auto.tick() == "codex review T-001"
    for n in (1, 2):
        assert auto.tick() == "claude implement T-001" and status(dbp, tid) == "todo"
        assert auto.tick() is None and set(quota.active(dbp)) == {"claude"}  # 还没到恢复时间：只等待
        t = auto.status()["tasks"]["T-001"]
        assert (t["rounds"], t["paused"]) == (1, ""), n
        restore(dbp)
    assert json.loads((auto.dir / "state.json").read_text(encoding="utf-8"))["quota"] == {"T-001": 2}
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "submit")
    assert auto.tick() == "claude implement T-001" and status(dbp, tid) == "review"  # 到了恢复时间：不用人点「继续」
    assert len(calls(tmp_path)) == 4 and all("自动第 2 轮，最多 3 轮" in c["prompt"] for c in calls(tmp_path)[1:])
    monkeypatch.setenv("FAKE_AUTO_CODEX", "pass")
    assert auto.tick() == "codex review T-001" and status(dbp, tid) == "approve"
    assert "自动第 2 轮，最多 3 轮" in calls(tmp_path)[-1]["prompt"] and auto.status()["tasks"]["T-001"]["rounds"] == 2


def test_review_hit_by_quota_gives_its_round_back(make, project, dbp, tmp_path, monkeypatch, quota_out):
    """评审方额度用完：调起时算的那一轮退回去（等待不计入轮数），只记等待次数；恢复后自动重新评审，还是第 1 轮。"""
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "quota")
    auto = make(reviewer_order=["claude"])
    tid = to_review(dbp, project, "codex")
    assert auto.tick() == "claude review T-001" and status(dbp, tid) == "review" and auto.tick() is None
    st = json.loads((auto.dir / "state.json").read_text(encoding="utf-8"))
    assert (st["rounds"], st["quota"], st["paused"]) == ({"T-001": 0}, {"T-001": 1}, {})
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "pass")
    restore(dbp)
    assert auto.tick() == "claude review T-001" and status(dbp, tid) == "approve"
    assert auto.status()["tasks"]["T-001"]["rounds"] == 1 and all("自动第 1 轮" in c["prompt"] for c in calls(tmp_path))


def test_limit_set_by_human_still_pauses(make, project, dbp, tmp_path):
    """人在额度面板上设的限流（备注不是 Nexus 的）保持原来的行为：没有可用的成员就暂停。"""
    nx.set_agent_limit(dbp, "codex", (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(), "人设的")
    auto = make(reviewer_order=["codex"])
    to_review(dbp, project)
    assert auto.tick() is None and "没有可用的评审方" in auto.status()["tasks"]["T-001"]["paused"] and quota.active(dbp) == {}


# ---------- 只释放这次自动调用自己的领取（T-119） ----------


def join(dbp, tid):
    """测试进程接着当刚退出的假 CLI 那个会话：用它领取时的领取码（T-137）。假 CLI 没有领取过的（测试进程自己领取的）不用。"""
    if (path := Path(os.environ["FAKE_AUTO_RECORD"] + ".code")).exists():
        claims.HELD[claims._key(dbp, tid)] = path.read_text(encoding="utf-8")


def again(dbp, project, tid, who="claude"):
    """交还以后又被领取（像人工会话那样）。"""
    join(dbp, tid)
    nx.handoff(dbp, Git(project), "claude", tid, "交还")
    nx.claim(dbp, Git(project), who, tid)


def on_exit(auto, monkeypatch, act):
    """CLI 退出之后、额度处理之前做 act：任务库里的事件与调用期间做的相同。"""
    real = auto._invoke

    def invoke(*args, **kw):
        result = real(*args, **kw)
        act()
        return result

    monkeypatch.setattr(auto, "_invoke", invoke)


def state_of(auto) -> dict:
    return json.loads((auto.dir / "state.json").read_text(encoding="utf-8"))


def assert_taken(auto, dbp, tid, status_, owner, last):
    """新的领取和事件都没动，限流照常标记，不计等待次数，只暂停这个任务，自动流转没有停下。"""
    detail = nx.task_detail(dbp, tid)
    assert (detail["task"]["status"], detail["task"]["owner"]) == (status_, owner)
    assert detail["events"][-1]["action"] == last and quota.RELEASE not in [e["detail"] for e in detail["events"]]
    st = state_of(auto)
    assert (st["quota"], st["paused"]) == ({}, {"T-001": "额度用完，但任务已被重新领取，请人处理"})
    assert set(quota.active(dbp)) == {"claude"} and auto.enabled and not auto.halt
    assert auto.tick() is None and auto.enabled


@pytest.mark.parametrize("who", ["claude", "codex"])
def test_task_claimed_again_is_not_released(first_md, make, project, dbp, monkeypatch, quota_out, who):
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "claim+quota")
    auto = make()
    tid = new(auto, "claude")
    on_exit(auto, monkeypatch, lambda: again(dbp, project, tid, who))
    assert auto.tick() == "claude first T-001"
    assert_taken(auto, dbp, tid, "doing", who, "claim")


def test_review_claimed_again_is_not_released(make, project, dbp, monkeypatch, quota_out):
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "quota")
    auto = make(reviewer_order=["claude"])
    tid = to_review(dbp, project, "codex")

    def act():
        nx.claim(dbp, Git(project), "claude", tid)
        again(dbp, project, tid)

    on_exit(auto, monkeypatch, act)
    assert auto.tick() == "claude review T-001"
    assert_taken(auto, dbp, tid, "reviewing", "claude", "claim")
    assert state_of(auto)["rounds"] == {"T-001": 0}  # 这次没有评审成，调起时算的那一轮照常退回


@pytest.mark.parametrize("change,status_,owner,last", [
    ("again", "doing", "claude", "claim"), ("handoff", "todo", None, "handoff"), ("reclaim", "doing", "claude", "reclaim")])
def test_change_between_check_and_release_refuses_release(first_md, make, project, dbp, monkeypatch, quota_out, change, status_, owner, last):
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "claim+quota")
    auto = make()
    tid = new(auto, "claude")
    real = nx.handoff

    def late(*args, **kw):
        assert kw["expected_claim"] == nx.task_detail(dbp, tid)["events"][-1]["id"]  # 核对已经通过
        monkeypatch.setattr(nx, "handoff", real)
        join(dbp, tid)
        {"again": lambda: again(dbp, project, tid), "handoff": lambda: real(dbp, Git(project), "claude", tid, "交还"),
         "reclaim": lambda: nx.claim(dbp, Git(project), "claude", tid)}[change]()
        return real(*args, **kw)

    monkeypatch.setattr(nx, "handoff", late)
    assert auto.tick() == "claude first T-001"
    assert_taken(auto, dbp, tid, status_, owner, last)


def test_other_release_error_is_still_reported(first_md, make, dbp, monkeypatch, quota_out):
    """领取没有变化、释放因为别的原因失败：不当成重新领取。"""
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "claim+quota")
    auto = make()
    new(auto, "claude")

    def broken(*args, **kw):
        raise nx.NexusError("git 出错")

    monkeypatch.setattr(nx, "handoff", broken)
    with pytest.raises(nx.NexusError, match="git 出错"):
        auto.tick()
    assert state_of(auto)["paused"] == {}


def test_repeated_claim_task_is_still_released(first_md, make, project, dbp, monkeypatch, quota_out):
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "claim+quota")
    auto = make()
    tid = new(auto, "claude")
    on_exit(auto, monkeypatch, lambda: [join(dbp, tid), *(nx.claim(dbp, Git(project), "claude", tid) for _ in range(2))])
    assert auto.tick() == "claude first T-001"
    events = nx.task_detail(dbp, tid)["events"]
    assert [e["action"] for e in events[-4:]] == ["claim", "reclaim", "reclaim", "handoff"] and events[-1]["detail"] == quota.RELEASE
    assert status(dbp, tid) == "todo" and (state_of(auto)["quota"], state_of(auto)["paused"]) == ({"T-001": 1}, {})


def test_claimed_review_is_released_and_gives_its_round_back(make, project, dbp, monkeypatch, quota_out):
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "quota")
    auto = make(reviewer_order=["claude"])
    tid = to_review(dbp, project, "codex")
    on_exit(auto, monkeypatch, lambda: nx.claim(dbp, Git(project), "claude", tid))
    assert auto.tick() == "claude review T-001" and status(dbp, tid) == "review"
    st = state_of(auto)
    assert (st["rounds"], st["quota"], st["paused"]) == ({"T-001": 0}, {"T-001": 1}, {})


# ---------- 提醒 ----------


def test_quota_notice_has_fixed_text_and_closes_after_reset(make, project, dbp, tmp_path, monkeypatch, fake_gh, quota_out):
    notify_toml(project)
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "claim+quota")
    auto = make()
    to_review(dbp, project)
    n = notifier(auto)
    assert auto.tick() == "codex review T-001" and auto.tick() == "claude implement T-001"
    n.sync()
    n.sync()  # 不重复开
    [issue] = opened(fake_gh)
    hhmm = f"{datetime.fromisoformat(nx.active_limit_until(dbp, 'claude')).astimezone():%H:%M}"
    assert issue["title"] == f"[{project.name}] Claude 额度用完，预计 {hhmm} 恢复"
    assert body(issue) == [f"- 项目：{project.name}", f"- 事件：Claude 额度用完，预计 {hhmm} 恢复", f"- 原因：{notify.QUOTA}"]
    sent = json.dumps(gh_calls(fake_gh), ensure_ascii=False)
    for words in ("hit your", "America/New_York", "usage_limit", "做到一半"):
        assert words not in sent
    restore(dbp)
    n.sync()
    assert requests(fake_gh)[2:] == [("PATCH", f"repos/{REPO}/issues/1")]


@pytest.mark.parametrize("change", [{}, {"api_error": "overloaded_error"}])
def test_unknown_error_pauses_with_error_notice_closed_after_resume(make, project, dbp, tmp_path, monkeypatch, fake_gh, change):
    """认不出的出错（Codex 报错退出；Claude 的其他 API 错误）：照旧暂停，提醒「T-xxx 调用出错，已暂停」，人「继续」后关闭。"""
    notify_toml(project)
    monkeypatch.setenv("FAKE_AUTO_QUOTA", out(**change))
    monkeypatch.setenv("FAKE_AUTO_CODEX", "error")
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "quota")
    auto = make(reviewer_order=["claude", "codex"] if change else ["codex"])
    to_review(dbp, project, "codex" if change else "claude")
    n = notifier(auto)
    agent = "claude" if change else "codex"
    assert auto.tick() == f"{agent} review T-001" and status(dbp, 1) == "review"
    paused = auto.status()["tasks"]["T-001"]["paused"]
    assert paused.startswith(quota.ERROR) and "不自动重试" in paused and quota.active(dbp) == {}
    assert nx.active_limit_until(dbp, agent) is None and auto.tick() is None and len(calls(tmp_path)) == 1
    n.sync()
    [issue] = opened(fake_gh)
    assert issue["title"] == f"[{project.name}] T-001 调用出错，已暂停"
    assert body(issue) == [f"- 项目：{project.name}", "- 任务：T-001", "- 事件：调用出错，已暂停",  # 没有任务标题，只有生成的字段
                           "- 原因：CLI 调用出错（报错、超时，或认不出的额度提示），详情见看板日志"]
    sent = json.dumps(gh_calls(fake_gh), ensure_ascii=False)
    for words in ("quota exceeded", "overloaded", "hit your", nx.task_detail(dbp, 1)["task"]["title"], paused):
        assert words not in sent
    auto.resume("T-001")
    n.sync()
    assert requests(fake_gh)[2:] == [("PATCH", f"repos/{REPO}/issues/1")]


@pytest.mark.parametrize("reason,text", [
    (f"{quota.ERROR}：claude 返工结束后 T-001 的状态没有按预期变化：AGENT", "CLI 调用出错（报错、超时，或认不出的额度提示），详情见看板日志"),
    (quota.TOO_MANY, "因额度用完等待超过 3 次")])
def test_new_pause_reasons_become_fixed_text(reason, text):
    assert notify.fixed(reason, notify.PAUSES) == text


def test_code_budget():
    """行数预算见 CONFIRMED.md「额度看板」「自动测试」「界面调整」「审计高危修复」「任务分支准备」「任务独立目录 G4」「任务独立目录 G4 收尾」「G5 预算调整」「安全小修」「沙箱隔离」「收尾小修」「用 API 接入模型」「安装和首次使用向导」「英文界面」。"""
    lines = lambda name: len((ROOT / "nexus" / "auto" / name).read_text(encoding="utf-8").splitlines())  # noqa: E731
    assert lines("quota.py") <= 240 and lines("scheduler.py") <= 805 and lines("notify.py") <= 268


def test_marks_written_before_the_rename_still_count(dbp):
    """改名（T-148）以前写进任务库的备注照样认；人写的备注不算 Nexus 自动做的。"""
    until = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat(timespec="seconds")
    for memo, mine in (("Nexus 识别到额度用完，自动标记限流", True), (quota.MEMO, True), ("我自己标的", False), (None, False)):
        nx.set_agent_limit(dbp, "claude", until, memo)
        assert ("claude" in quota.active(dbp)) is mine and quota.waiting(dbp, ["claude"]) is mine, memo


def test_only_handoffs_by_the_agents_are_counted(dbp):
    """连续交还只数 AI 自己交还的（T-155）：人点的和 Nexus 自动做的释放，不管原因写的什么都不算；「继续」以前的也不算，别的任务的不混进来。"""
    tid, other = (nx.create_task(dbp, "任务", "规格") for _ in range(2))

    def count() -> int:
        with nx._read(dbp) as conn:
            return conn.execute(f"SELECT {quota.HANDOFFS} FROM events WHERE task_id=? AND action='create'", (tid,)).fetchone()[0]

    def add(actor: str, detail: str, task: int = tid) -> int:
        with nx._tx(dbp) as conn:
            nx._event(conn, task, actor, "handoff", "doing", "todo", detail)
        return count()

    assert [add("human", why) for why in ("额度用完，Nexus 自动释放（保留返工状态和工作区改动）", quota.RELEASE, "看板中断，人工释放并继续", "人工释放")] == [0] * 4
    assert (add("claude", quota.RELEASE), add("codex", "做不完"), add("claude", "别的任务", other)) == (1, 2, 2)
    nx.recount(dbp, other)
    assert count() == 2
    nx.recount(dbp, tid)
    assert (count(), add("human", "人工释放"), add("claude", "又没做完")) == (0, 0, 1)
