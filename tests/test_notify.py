"""T-024 需要人工处理时在 GitHub 开 issue 提醒。

所有 gh 调用都换成 python tests/fake_gh.py（autouse 的 fake_gh fixture，看板 mount 起的后台线程也一样），测试绝不会调用真实的 gh
或访问网络；被调起的 CLI 照 test_auto.py 换成 tests/fake_auto_cli.py。Notifier.sync() 同步检查一次，测试不依赖后台线程的时机。
去重记录、gh 失败、多实例、令牌和看板的测试在 test_notify_board.py（交接包不附 20 KB 以上的未跟踪文件，所以分成两个文件）。
"""

from __future__ import annotations

import json
import os
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

from nexus import db as nx
from nexus.auto import notify, scheduler, starter
from nexus.auto.scheduler import Auto
from nexus.gitops import Git

from .conftest import commit_all, git
from .test_auto import ROOT, fake_clis, make, project, status, to_review  # noqa: F401

FAKE_GH = str(Path(__file__).with_name("fake_gh.py"))
REPO, OTHER_REPO = "nexus-owner/nexus-notify", "nexus-owner/other-notify"
TITLE = "人写的任务标题"
AGENT = {"note": "AGENT-NOTE-7f3", "summary": "AGENT-SUMMARY-7f3", "review": "AGENT-REVIEW-7f3"}  # agent 写的文字，不能出现在 issue 里
GH_TOKENS = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN")


@pytest.fixture(autouse=True)
def fake_gh(monkeypatch, tmp_path) -> Path:
    """gh 一律换成假的：返回记录文件（每次调用一行）。人工运行测试的环境里可能有真实的 GitHub 令牌：四个令牌变量一律去掉，
    只有令牌专项测试设固定测试值；假 gh 也只记录「是否带有令牌」（布尔值），不记录令牌原值。"""
    record = tmp_path / "gh.jsonl"
    monkeypatch.setenv("FAKE_GH_RECORD", str(record))
    monkeypatch.delenv("FAKE_GH_MODE", raising=False)
    for name in GH_TOKENS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(notify.Notifier, "_argv", lambda self: [sys.executable, FAKE_GH])
    return record


def notifier(auto: Auto) -> notify.Notifier:
    """看板上的 Notifier（接管 auto.enable），人随后打开开关：这时从 HEAD 读一次 notify.toml 并缓存。"""
    n = notify.Notifier(auto)
    auto.enable(True)
    return n


def gh_calls(record: Path) -> list[dict]:
    return [json.loads(line) for line in record.read_text(encoding="utf-8").splitlines()] if record.exists() else []


def requests(record: Path) -> list[tuple[str, str]]:
    """(方法, 接口路径)：fake_gh 收到的参数是 api --method <方法> <接口路径> [--input -]。"""
    return [(c["args"][2], c["args"][3]) for c in gh_calls(record)]


def opened(record: Path) -> list[dict]:
    """开过的 issue（POST 的 stdin）。"""
    return [c["input"] for c in gh_calls(record) if c["args"][2] == "POST"]


def notify_toml(project: Path, text: str = f'[github]\nrepo = "{REPO}"\n', commit: bool = True) -> None:
    (project / ".nexus" / "notify.toml").write_text(text, encoding="utf-8")
    if commit:
        git(project, "add", ".nexus/notify.toml")
        git(project, "commit", "-q", "--no-verify", "-m", "notify config")


def to_approve(dbp: Path, project: Path) -> int:
    """人工会话走完一遍：claude 实现（写笔记、提交说明），codex 评审通过 → approve。笔记、说明、评审意见都带 AGENT 标记。"""
    g = Git(project)
    tid = nx.create_task(dbp, TITLE, "## 验收标准\n- 测试通过")
    nx.claim(dbp, g, "claude", tid)
    nx.add_note(dbp, "claude", tid, AGENT["note"])
    (project / "app.py").write_text(f"print('T-{tid:03d}')\n", encoding="utf-8")
    nx.submit(dbp, g, "claude", tid, AGENT["summary"])
    nx.claim(dbp, g, "codex", tid)
    nx.submit(dbp, g, "codex", tid, AGENT["review"], verdict="pass")
    return tid


def finish(dbp: Path, project: Path, tid: int) -> None:
    commit_all(project, f"T-{tid:03d}")
    nx.mark_done(dbp, Git(project), tid)


def body(issue: dict) -> list[str]:
    """正文的各行，去掉时间那一行（时间每次不同）。"""
    lines = issue["body"].splitlines()
    assert sum(line.startswith("- 时间：") for line in lines) == 1
    return [line for line in lines if not line.startswith("- 时间：")]


# ---------- 没有配置时完全不发；只认 HEAD 里格式合格的那一个仓库 ----------


def test_no_config_sends_nothing(make, project, dbp, fake_gh):
    auto = make()
    n = notifier(auto)
    to_approve(dbp, project)
    auto._pause("T-001", "已达自动轮数上限，等你决定（上限 3 轮）")
    with auto.cond:
        auto._off("检测到受保护路径相对 HEAD 有改动：.claude/x。")
    n.sync()
    assert gh_calls(fake_gh) == [] and n.status()["repo"] is None and n.status()["problem"] == "" and n.status()["loaded"]
    notify_toml(project, commit=False)  # 工作区里有、但 HEAD 里没有：同样不发，人打开开关时看板提示要提交
    auto.enable(True)
    n.sync()
    assert gh_calls(fake_gh) == [] and "还没提交" in n.status()["problem"]


@pytest.mark.parametrize("text", [
    '[github]\nrepo = "owner"\n', '[github]\nrepo = "-owner/x"\n', '[github]\nrepo = "owner-/x"\n', '[github]\nrepo = "a--b/x"\n',
    '[github]\nrepo = "owner/.."\n', '[github]\nrepo = "owner/."\n', '[github]\nrepo = "owner/x y"\n', '[github]\nrepo = "owner/x;calc"\n',
    '[github]\nrepo = "owner/x/../y"\n', '[github]\nrepo = "https://github.com/owner/x"\n', f'[github]\nrepo = "{"a" * 40}/x"\n',
    f'[github]\nrepo = "owner/{"x" * 101}"\n', '[github]\nrepo = "owner/x\\n--hostname=evil"\n', '[github]\nrepo = ["owner/x"]\n',
    '[github]\nrepo = "owner/x"\nlabel = "y"\n', '[github]\nrepo = "owner/x"\n[more]\na = 1\n', '[other]\nrepo = "owner/x"\n',
    'repo = "owner/x"\n', "[github\nrepo = \n"])
def test_bad_config_sends_nothing(make, project, dbp, fake_gh, text):
    notify_toml(project, text)
    auto = make()
    to_approve(dbp, project)
    n = notifier(auto)
    n.sync()
    assert gh_calls(fake_gh) == [] and ".nexus/notify.toml" in n.status()["problem"] and n.status()["repo"] is None
    assert auto.enabled  # 提醒的配置有问题只提示，不挡自动流转的开关


@pytest.mark.parametrize("name", ["a/b", "a-b/c.d_e", "A1/.github", f"{'a' * 39}/{'x' * 100}"])
def test_good_repo_names(make, project, dbp, fake_gh, name):
    notify_toml(project, f'[github]\nrepo = "{name}"\n')
    auto = make()
    to_approve(dbp, project)
    notifier(auto).sync()
    assert requests(fake_gh) == [("GET", f"repos/{name}"), ("POST", f"repos/{name}/issues")]


def test_repo_is_read_when_switch_opens_and_cached(make, project, dbp, fake_gh):
    """仓库和 auto.toml 一样在人打开开关时从 HEAD 读一次并缓存：看板启动后开关打开之前不读、不发；工作区里没提交的改动、开关开着
    或关着时提交的改动都不生效，下次人打开开关时才重新读。换了仓库就只在新仓库里开、关，旧仓库里的 issue 不再碰。"""
    notify_toml(project)
    auto = make()
    tid = to_approve(dbp, project)
    n = notify.Notifier(auto)  # 看板启动（make 打开的开关没经过 Notifier，相当于还没打开过）
    n.sync()
    assert gh_calls(fake_gh) == [] and n.status()["loaded"] is False and n.status()["repo"] is None
    auto.enable(True)  # 人打开开关：读入 REPO
    assert n.status()["repo"] == REPO and n.status()["loaded"] is True
    notify_toml(project, '[github]\nrepo = "attacker/public"\n', commit=False)  # 工作区里改了、没提交：不生效
    n.sync()
    assert requests(fake_gh) == [("GET", f"repos/{REPO}"), ("POST", f"repos/{REPO}/issues")]
    notify_toml(project, f'[github]\nrepo = "{OTHER_REPO}"\n')  # 开关开着时提交了新仓库：不重读 HEAD
    n.sync()
    auto.enable(False)  # 关着时同样不生效
    n.sync()
    assert len(gh_calls(fake_gh)) == 2 and n.status()["repo"] == REPO
    auto.enable(True)  # 人下次打开开关时重新读
    n.sync()
    finish(dbp, project, tid)
    n.sync()
    assert requests(fake_gh)[2:] == [("GET", f"repos/{OTHER_REPO}"), ("POST", f"repos/{OTHER_REPO}/issues"),
                                     ("PATCH", f"repos/{OTHER_REPO}/issues/2")]  # 假 gh 的 issue 号是全局第几次 POST
    assert "attacker" not in json.dumps(gh_calls(fake_gh))


def test_halt_after_agent_retargets_head_goes_to_original_repo(make, project, dbp, fake_gh, monkeypatch):
    """自动调用期间 agent 把 HEAD 里的 notify.toml 改成另一个仓库并提交，调度器因 HEAD 变了整体停下：停下提醒（以及别的事件）
    仍发往人打开开关时读入的原仓库，新仓库一次都不碰；之后照样不重读 HEAD。"""
    notify_toml(project)
    auto = make()
    n = notifier(auto)
    to_review(dbp, project)
    monkeypatch.setenv("FAKE_AUTO_REPO", OTHER_REPO)
    monkeypatch.setenv("FAKE_AUTO_CODEX", "retarget+pass")
    assert auto.tick() == "codex review T-001"
    assert OTHER_REPO in git(project, "show", "HEAD:.nexus/notify.toml")  # HEAD 里已经是另一个仓库
    assert not auto.enabled and "HEAD（运行期间" in auto.halt and status(dbp, 1) == "approve"
    n.sync()
    n.sync()
    assert {path.split("/issues")[0] for _, path in requests(fake_gh)} == {f"repos/{REPO}"}
    assert [i["title"] for i in opened(fake_gh)] == [f"[{project.name}] T-001 等你确认", f"[{project.name}] 自动流转已停下"]
    assert "- 原因：受保护路径相对 HEAD 有改动（具体文件见看板）" in body(opened(fake_gh)[1])
    assert n.status()["repo"] == REPO and OTHER_REPO not in json.dumps(gh_calls(fake_gh))


def test_public_repo_is_refused(make, project, dbp, fake_gh, monkeypatch):
    notify_toml(project)
    auto = make()
    to_approve(dbp, project)
    monkeypatch.setenv("FAKE_GH_MODE", "public")
    n = notifier(auto)
    n.sync()
    assert requests(fake_gh) == [("GET", f"repos/{REPO}")] and "不是私有仓库" in n.status()["problem"]


# ---------- 事件：标题、正文固定；同一事件不重复开；解除后关闭 ----------


@pytest.mark.parametrize("how", ["done", "reject"])
def test_approve_opens_once_and_closes_when_resolved(make, project, dbp, fake_gh, how):
    notify_toml(project)
    auto = make()
    tid = to_approve(dbp, project)
    n = notifier(auto)
    n.sync()
    n.sync()
    notifier(auto).sync()  # 看板重启、人再打开开关：读 notify.json（已开的 issue），同样不重复开
    records = gh_calls(fake_gh)
    assert [c["args"] for c in records] == [["api", "--method", "GET", f"repos/{REPO}"],
                                            ["api", "--method", "POST", f"repos/{REPO}/issues", "--input", "-"]]
    assert all(os.path.samefile(c["cwd"], auto.dir) and c["prompt"] == "1" for c in records)  # 在数据目录里运行，不在项目里
    assert all(c["token"] is False for c in records)  # fixture 去掉了人工环境里的令牌
    issue = records[1]["input"]
    assert set(issue) == {"title", "body"} and issue["title"] == f"[{project.name}] T-001 等你确认"
    assert body(issue) == [f"- 项目：{project.name}", "- 任务：T-001", f"- 任务标题：{TITLE}", "- 事件：等你确认"]
    assert n.status() == {"repo": REPO, "problem": "", "checked": n.status()["checked"], "loaded": True, "owner": True}
    finish(dbp, project, tid) if how == "done" else nx.reject(dbp, tid, "人工打回")
    n.sync()
    n.sync()
    assert requests(fake_gh)[2:] == [("PATCH", f"repos/{REPO}/issues/1")]
    assert gh_calls(fake_gh)[2]["input"] == {"state": "closed", "state_reason": "completed"}
    assert json.loads((auto.dir / "notify.json").read_text(encoding="utf-8")) == {"repo": REPO, "open": {}}


def test_pause_opens_with_fixed_reason_and_closes_after_resume(make, project, dbp, fake_gh):
    notify_toml(project)
    auto = make()
    tid = nx.create_task(dbp, TITLE, "## 验收标准\n- 测试通过")
    auto._pause("T-001", "已达自动轮数上限，等你决定（上限 3 轮）")
    n = notifier(auto)
    n.sync()
    [issue] = opened(fake_gh)
    assert issue["title"] == f"[{project.name}] T-001 已暂停"
    assert body(issue) == [f"- 项目：{project.name}", "- 任务：T-001", f"- 任务标题：{TITLE}", "- 事件：已暂停", "- 原因：已达自动轮数上限"]
    auto.resume(tid)
    n.sync()
    assert requests(fake_gh)[2:] == [("PATCH", f"repos/{REPO}/issues/1")]


def test_issue_text_has_no_agent_words(make, project, dbp, fake_gh, tmp_path, monkeypatch):
    """真实地走一遍：评审 fail（评审意见）→ 返工报错退出（stderr 进了暂停原因和日志）→ 暂停；另一个任务人工走到 approve（笔记、
    提交说明、评审意见）。issue 的标题和正文里一个 agent 写的字都没有，原因是固定文案。"""
    notify_toml(project)
    auto = make()
    tid = to_review(dbp, project)
    monkeypatch.setenv("FAKE_AUTO_CODEX", "fail")
    assert auto.tick() == "codex review T-001" and status(dbp, tid) == "todo"
    monkeypatch.setenv("FAKE_AUTO_CLAUDE", "error")
    assert auto.tick() == "claude implement T-001"
    reason = auto.status()["tasks"]["T-001"]["paused"]
    assert "quota exceeded: simulated" in reason  # 暂停原因的原文里带着 CLI 的 stderr
    commit_all(project, "T-001 so far")
    to_approve(dbp, project)
    n = notifier(auto)
    n.sync()
    issues = opened(fake_gh)
    assert [i["title"] for i in issues] == [f"[{project.name}] T-002 等你确认", f"[{project.name}] T-001 调用出错，已暂停"]  # T-031
    assert "- 原因：CLI 调用出错（报错、超时，或认不出的额度提示），详情见看板日志" in body(issues[1])
    sent = json.dumps(gh_calls(fake_gh), ensure_ascii=False)
    log = next((auto.dir / "T-001").glob("*-claude.log")).read_text(encoding="utf-8")
    assert "quota exceeded" in log
    for words in [*AGENT.values(), "quota exceeded", "simulated", "必须修改 app.py", "评审结论", "----- 提示词", reason]:
        assert words not in sent


def test_halt_opens_with_fixed_reason_but_manual_stop_does_not(make, project, dbp, fake_gh):
    notify_toml(project)
    auto = make()
    n = notifier(auto)
    auto.stop()  # 人点的「立即停止」：不提醒
    n.sync()
    assert gh_calls(fake_gh) == []
    auto.enable(True)
    to_review(dbp, project)
    evil = project / ".claude" / "AGENT-FILENAME-7f3.md"  # agent 在受保护路径里建的文件：文件名不能进 issue
    evil.write_text("x\n", encoding="utf-8")
    assert auto.tick() is None and not auto.enabled and "AGENT-FILENAME-7f3" in auto.halt
    n.sync()
    [issue] = opened(fake_gh)
    assert issue["title"] == f"[{project.name}] 自动流转已停下"
    assert body(issue) == [f"- 项目：{project.name}", "- 事件：自动流转已停下", "- 原因：受保护路径相对 HEAD 有改动（具体文件见看板）"]
    assert "AGENT-FILENAME" not in json.dumps(gh_calls(fake_gh), ensure_ascii=False)
    evil.unlink()
    auto.enable(True)  # 人处理过、重新打开开关：解除
    n.sync()
    assert requests(fake_gh)[2:] == [("PATCH", f"repos/{REPO}/issues/1")]


def test_daily_limit_opens_and_closes_next_day(make, project, dbp, fake_gh):
    notify_toml(project)
    auto = make(daily_runs=1)
    n = notifier(auto)
    n.sync()
    assert gh_calls(fake_gh) == []
    with auto.cond:
        auto._update(lambda st: st.update(day=date.today().isoformat(), runs=1))
    n.sync()
    n.sync()
    [issue] = opened(fake_gh)
    assert issue["title"] == f"[{project.name}] 已达每日调用上限"
    assert body(issue) == [f"- 项目：{project.name}", "- 事件：已达每日调用上限", "- 原因：今天的自动调用次数已达上限（1 次），明天恢复"]
    with auto.cond:  # 换了一天
        auto._update(lambda st: st.update(day=(date.today() - timedelta(days=1)).isoformat()))
    n.sync()
    assert requests(fake_gh)[2:] == [("PATCH", f"repos/{REPO}/issues/1")]


def test_broken_counter_file_halts_and_keeps_pause_issue(make, project, dbp, fake_gh):
    notify_toml(project)
    auto = make()
    nx.create_task(dbp, TITLE, "## 验收标准\n- 测试通过")
    auto._pause("T-001", scheduler.HANDOFFS)
    n = notifier(auto)
    n.sync()
    (auto.dir / "state.json").write_text("{broken", encoding="utf-8")
    assert auto.tick() is None and not auto.enabled
    n.sync()
    assert [i["title"] for i in opened(fake_gh)] == [f"[{project.name}] T-001 已暂停", f"[{project.name}] 自动流转已停下"]
    assert "- 原因：连续交还两次，需要人工处理" in body(opened(fake_gh)[0])
    assert "- 原因：计数文件读不了或内容异常" in body(opened(fake_gh)[1])
    assert "PATCH" not in [m for m, _ in requests(fake_gh)]  # 不知道哪些任务暂停着：已开的「已暂停」先不关


@pytest.mark.parametrize("reason,text", [
    (f"{scheduler.HANDOFFS}。AI 最近一次交还的原因：F:/x 里缺权限。处理好以后，在任务页点「继续」", "连续交还两次，需要人工处理"),  # T-155：原因不发到外面
    ("已达自动轮数上限，等你决定（上限 3 轮）", "已达自动轮数上限"),
    (starter.NO_TEMPLATE, "没有第一次实现的提示词模板 .nexus/auto/first.md"),
    (f"{starter.NO_DIR}：F:/x-wt/T-012 已经存在", "没有建成任务目录，详情见看板"),
    ("没有可用的评审方（codex 被标记限流至 2026-12-09T10:00:00+00:00），等你处理", "没有可用的评审方或实现方（没有配置命令、被标记限流或找不到命令）"),
    ("codex 评审结束后 T-001 的状态没有按预期变化（现在是 reviewing）：AGENT 写的", "调用结束后任务状态没有按预期变化（超时、报错或额度用完）"),
    ("AGENT 写的任何东西", notify.OTHER)])
def test_pause_reasons_become_fixed_text(reason, text):
    assert notify.fixed(reason, notify.PAUSES) == text


@pytest.mark.parametrize("reason,text", [
    ("检测到受保护路径相对 HEAD 有改动：.claude/AGENT。", "受保护路径相对 HEAD 有改动（具体文件见看板）"),
    ("检测到 T-012 的任务目录 F:/x-wt/T-012 里受保护路径相对同步点 abc 有改动：.claude/AGENT。", "任务目录里有不允许的改动（具体见看板）"),
    ("计数文件 F:/x/state.json 读不了或内容异常（AGENT）", "计数文件读不了或内容异常"),
    ("自动开工记录 F:/x/starts.json 读不了或内容异常（AGENT）", "自动开工记录读不了或内容异常"),
    ("自动流转出错，已关闭：AGENT", "自动流转出错"), ("AGENT 写的任何东西", notify.OTHER)])
def test_halt_reasons_become_fixed_text(reason, text):
    assert notify.fixed(reason, notify.HALTS) == text


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_issue_follows_the_display_language_and_keeps_user_content(make, project, dbp, fake_gh, monkeypatch, lang):
    """T-152：中文系统上和以前一样，其他用英文。任务标题原样，哪怕它正好像一句后台的提示。"""
    monkeypatch.setenv("NEXUS_LANG", lang)
    notify_toml(project)
    auto = make()
    n, title = notifier(auto), "已登录）；{0} 已停止：等你确认"
    key, name = f"T-{nx.create_task(dbp, title, '规格'):03d}", project.name
    auto._pause(key, "已达自动轮数上限，等你决定（上限 3 轮）")
    n.sync()
    [issue] = opened(fake_gh)
    lines = [line for line in issue["body"].splitlines() if not line.startswith(("- 时间：", "- Time: "))]
    if lang == "zh":
        assert issue["title"] == f"[{name}] {key} 已暂停"
        assert lines == [f"- 项目：{name}", f"- 任务：{key}", f"- 任务标题：{title}", "- 事件：已暂停", "- 原因：已达自动轮数上限"]
    else:
        assert issue["title"] == f"[{name}] {key} Paused"
        assert lines == [f"- Project: {name}", f"- Task: {key}", f"- Task title: {title}", "- Event: Paused", "- Reason: Reached the limit of automatic rounds"]


def test_code_budget():
    """GitHub 提醒的代码在 nexus/auto/notify.py，单独计算（268 行，人已批准：T-068 全量测试通过后再提醒）。"""
    assert len((ROOT / "nexus" / "auto" / "notify.py").read_text(encoding="utf-8").splitlines()) <= 268
