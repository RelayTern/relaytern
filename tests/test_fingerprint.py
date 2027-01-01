"""SPEC 第 5、6 节：评审期间篡改工作区必须让提交被拒绝，并记录 tamper 事件。"""

import pytest

from nexus import db as nx
from nexus.db import NexusError


@pytest.fixture
def reviewing(dbp, gitops, repo):
    """实现者改了已跟踪文件并新建未跟踪文件后提交，claude 领取评审。"""
    tid = nx.create_task(dbp, "加功能", "规格")
    nx.claim(dbp, gitops, "codex", tid)
    (repo / "app.py").write_text("print('hi')\n", encoding="utf-8")
    (repo / "new_module.py").write_text("X = 1\n", encoding="utf-8")
    nx.submit(dbp, gitops, "codex", tid, "完成")
    nx.claim(dbp, gitops, "claude", tid)
    return tid


def _tamper_events(dbp, tid):
    return [e for e in nx.task_detail(dbp, tid)["events"] if e["action"] == "tamper"]


TAMPERS = {
    "modify_tracked": lambda repo: (repo / "app.py").write_text("print('hacked')\n", encoding="utf-8"),
    "new_untracked": lambda repo: (repo / "extra.txt").write_text("sneaky\n", encoding="utf-8"),
    "modify_untracked": lambda repo: (repo / "new_module.py").write_text("X = 2\n", encoding="utf-8"),
}


@pytest.mark.parametrize("verdict", ["pass", "fail"])
@pytest.mark.parametrize("kind", TAMPERS)
def test_tamper_rejected(dbp, gitops, repo, reviewing, kind, verdict):
    TAMPERS[kind](repo)
    with pytest.raises(NexusError, match="指纹"):
        nx.submit(dbp, gitops, "claude", reviewing, "看过了", verdict=verdict, findings="问题")
    t = nx.task_detail(dbp, reviewing)["task"]
    assert (t["status"], t["owner"]) == ("reviewing", "claude")
    events = _tamper_events(dbp, reviewing)
    assert len(events) == 1 and events[0]["actor"] == "claude"


def test_modify_untracked_changes_fingerprint_only_via_content(gitops, repo, reviewing):
    # 修改未跟踪文件内容时 git status 输出不变，只能靠内容哈希发现
    before_status, before_fp = gitops.status(), gitops.fingerprint()
    TAMPERS["modify_untracked"](repo)
    assert gitops.status() == before_status
    assert gitops.fingerprint() != before_fp


def test_nexus_dir_changes_are_ignored(dbp, gitops, repo, reviewing):
    nexus_dir = repo / ".nexus"
    nexus_dir.mkdir(exist_ok=True)
    (nexus_dir / "CONFIRMED.md").write_text("人工确认的事实\n", encoding="utf-8")
    (nexus_dir / "tasks").mkdir(exist_ok=True)
    (nexus_dir / "tasks" / "scratch.md").write_text("x\n", encoding="utf-8")
    t = nx.submit(dbp, gitops, "claude", reviewing, "通过", verdict="pass")
    assert t["status"] == "approve"
    assert _tamper_events(dbp, reviewing) == []


def test_ignored_files_do_not_affect_fingerprint(gitops, repo, reviewing):
    fp = gitops.fingerprint()
    (repo / "ignored.log").write_text("noise\n", encoding="utf-8")
    assert gitops.fingerprint() == fp
