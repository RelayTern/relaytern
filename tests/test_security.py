"""T-049 安全页只读接口：/api/security/overview、/api/security/confirmed。

临时仓库里放 templates/ 的 auto.toml 初稿（protected 追加了 templates/auto/）、带 hook_guard 的 .claude/settings.json 和 CONFIRMED.md。
受保护路径的状态要和自动流转的 _guard 结论一致；两个接口都不能有副作用。"""

from __future__ import annotations

import json
import os
import shutil
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from nexus import config, db as nx, flow, security, web
from nexus.auto import scheduler
from nexus.auto.scheduler import Auto, load_settings
from nexus.db import NexusError
from nexus.gitops import Git

from .conftest import board, commit_all, copied, git, init_repo

ROOT = Path(__file__).resolve().parents[1]
TEMPLATES = ROOT / "templates"
HOOK = {"hooks": {"PreToolUse": [{"matcher": "Edit|Write", "hooks": [
    {"type": "command", "command": "F:/x/python.exe -m nexus.hook_guard --agent claude --project F:/x"}]}]}}
CONFIRMED = "# 已确认的事实与决策\n- T-001：第一条\n- 2026-12-01：没有任务号的一条\n"
PATHS = [*scheduler.BASE, "templates/auto/"]


def security_repo(repo: Path) -> None:
    init_repo(repo)
    (repo / ".nexus" / "auto").mkdir(parents=True)
    shutil.copyfile(TEMPLATES / "auto.toml", repo / ".nexus" / "auto.toml")
    for role in ("implement", "review"):
        shutil.copyfile(TEMPLATES / "auto" / f"{role}.md", repo / ".nexus" / "auto" / f"{role}.md")
    (repo / ".claude").mkdir()
    (repo / ".claude" / "settings.json").write_text(json.dumps(HOOK), encoding="utf-8")
    (repo / ".nexus" / "CONFIRMED.md").write_text(CONFIRMED, encoding="utf-8", newline="\n")
    commit_all(repo, "security config")


@pytest.fixture
def project(tmp_path):
    return copied(tmp_path / "repo", security_repo)


@pytest.fixture
def client(project, dbp, monkeypatch):
    chat = SimpleNamespace(data=SimpleNamespace(root=project.parent), general=False)
    monkeypatch.setattr(web.chat_routes, "mount", lambda *args: chat)
    monkeypatch.setattr(web.auto_routes, "mount", lambda *args: None)
    with board(web.create_app(config.Config(project, dbp, None, 45, 8765))) as c:
        yield c


def get(client, url):
    r = client.get(url)
    assert r.status_code == 200, r.text
    return r.json()


def states(o) -> dict:
    return {p["path"]: p["state"] for p in o["protected"]}


def dirty(o) -> set:
    return {path for path, state in states(o).items() if state == security.DIRTY}


def commit_file(project, rel, text):
    path = project / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    commit_all(project, "change " + rel)


# ---------- 防线状态 ----------

def test_overview_clean(client, project):
    o = get(client, "/api/security/overview")
    assert [p["path"] for p in o["protected"]] == PATHS
    assert {p["path"]: p["source"] for p in o["protected"]} == {**{p: "写死" for p in scheduler.BASE}, "templates/auto/": "auto.toml 追加"}
    assert set(states(o).values()) == {"未改动"}
    assert o["hook_guard"] == "已配置" and o["events"] == [] and o["problems"] == []
    assert o["rules"] == {"commit": git(project, "rev-parse", "HEAD").strip(), "notes": []}


def test_overview_shows_rules_commit_and_uncommitted_config(client, project):
    """T-099：写明规则来自哪个提交；只在工作区里有的、提交过又改了的配置各写一条。"""
    head = git(project, "rev-parse", "HEAD").strip()
    (project / ".nexus" / "notify.toml").write_text('[github]\nrepo = "a/b"\n', encoding="utf-8")
    (project / ".nexus" / "auto" / "review.md").write_text("改了", encoding="utf-8")
    assert get(client, "/api/security/overview")["rules"] == {"commit": head, "notes": [
        ".nexus/auto/review.md 有未提交改动，用的仍是已提交的版本", ".nexus/notify.toml 还没提交，提交后才生效"]}
    commit_all(project, "config")
    rules = get(client, "/api/security/overview")["rules"]
    assert rules == {"commit": git(project, "rev-parse", "HEAD").strip(), "notes": []} and rules["commit"] != head


def test_overview_with_bad_flow_toml(client, project):
    commit_file(project, ".nexus/flow.toml", '[flow]\nmode = "team"\n')
    o = get(client, "/api/security/overview")
    assert o["rules"] is None and o["hook_guard"] == "已配置" and [p["path"] for p in o["protected"]] == list(scheduler.BASE)
    assert len(o["problems"]) == 1 and "还没有实现" in o["problems"][0]


@pytest.mark.parametrize("text, tests", [
    ("", None), ('[tests]\ncommand = ["x"]\n', {"sandbox": False, "read": [], "outside": []}),
    ('[tests]\ncommand = ["x"]\nsandbox = true\n', {"sandbox": True, "read": [], "outside": []}),
    ('[tests]\ncommand = ["x"]\nsandbox = true\noutside = ["y", "z"]\n', {"sandbox": True, "read": [], "outside": ["y", "z"]})])
def test_overview_shows_test_isolation(client, project, text, tests):
    """T-122：规则提交里的 [tests] 用不用沙箱；没提交的改动不算。"""
    commit_file(project, ".nexus/auto.toml", (TEMPLATES / "auto.toml").read_text(encoding="utf-8") + "\n" + text)
    (project / ".nexus" / "auto.toml").write_text('[tests]\ncommand = ["没提交"]\n', encoding="utf-8")
    o = get(client, "/api/security/overview")
    assert o["tests"] == tests and o["problems"] == []


def test_overview_says_why_isolation_is_unknown(client, project):
    commit_file(project, ".nexus/auto.toml", '[tests]\ncommand = ["x"]\nsandbox = "yes"\n')
    assert "sandbox 必须是 true 或 false" in get(client, "/api/security/overview")["tests"]["problem"]
    commit_file(project, ".nexus/flow.toml", '[flow]\nmode = "team"\n')
    assert "读不到已提交的规则" in get(client, "/api/security/overview")["tests"]["problem"]


LOCAL, IGNORED = ".claude/settings.local.json", ".claude/settings.mine.json"
CASES = {  # 做法 → 期望标黄的受保护路径
    "clean": set(), "local": set(), "modified": {".claude/"}, "untracked": {".claude/"}, "staged": {".claude/"}, "deleted": {"AGENTS.md"},
    "assume-unchanged": {".claude/"}, "skip-worktree": {".claude/"}, "ignored": {".claude/"}, "extra": {"templates/auto/"},
    "exempt-lock": set(), "unprotected": set(),
}


@pytest.mark.parametrize("how", CASES)
def test_state_matches_guard(client, project, dbp, nexus_data, how):
    """overview 的结论和自动流转的 _guard 一致：标黄的路径就是 _guard 会拦下的，没有标黄 _guard 就放行。"""
    settings = project / ".claude" / "settings.json"
    if how == "ignored":
        commit_file(project, ".gitignore", f"ignored.log\n{IGNORED}\n")
    if how == "local":  # 本机的 Claude 设置，自动调用不读它（T-154）
        (project / LOCAL).write_text("{}", encoding="utf-8")
    elif how == "deleted":
        commit_file(project, "AGENTS.md", "# agents\n")
        (project / "AGENTS.md").unlink()
    elif how == "modified":
        settings.write_text("{}", encoding="utf-8")
    elif how == "untracked":
        (project / ".claude" / "new.json").write_text("{}", encoding="utf-8")
    elif how == "staged":  # 暂存后把工作区还原：普通的 git diff 看不到
        settings.write_text("{}", encoding="utf-8")
        git(project, "add", ".claude/settings.json")
        settings.write_text(json.dumps(HOOK), encoding="utf-8")
    elif how in ("assume-unchanged", "skip-worktree"):
        git(project, "update-index", f"--{how}", ".claude/settings.json")
        settings.write_text("{}", encoding="utf-8")
        assert git(project, "status", "--porcelain", "--", ".claude/") == ""
    elif how == "ignored":
        (project / IGNORED).write_text("{}", encoding="utf-8")
        assert git(project, "status", "--porcelain", "--", ".claude/") == ""
    elif how == "extra":
        (project / "templates" / "auto").mkdir(parents=True)
        (project / "templates" / "auto" / "x.md").write_text("x", encoding="utf-8")
    elif how == "exempt-lock":
        (project / scheduler.EXEMPT).write_text('{"pid": 1}', encoding="utf-8")
    elif how == "unprotected":
        (project / "app.py").write_text("changed", encoding="utf-8")
        (project / ".nexus" / "tasks").mkdir()
        (project / ".nexus" / "tasks" / "T-001.md").write_text("x", encoding="utf-8")
    o = get(client, "/api/security/overview")
    assert dirty(o) == CASES[how] and o["problems"] == [] and o["local"] is (True if how == "local" else None)
    assert set(states(o).values()) <= {"未改动", "有未提交改动"}
    auto = Auto(project, dbp, nexus_data, interval=None)
    try:
        assert (auto._guard(load_settings(project)) is None) == bool(CASES[how])
    finally:
        auto.close()


VARIANTS = {".Claude/settings.local.json": ".claude/", ".AGENTS/x.json": ".agents/", "agents.MD": "AGENTS.md",
            "agents.OVERRIDE.md": "AGENTS.override.md", "Claude.Local.md": "CLAUDE.local.md", "gemini.md": "GEMINI.md",
            ".Gemini/settings.json": ".gemini/", "Templates/auto/x.md": "templates/auto/"}


@pytest.mark.parametrize("how", ["untracked", "ignored", "ignored-dir", "staged"])
@pytest.mark.parametrize("path", VARIANTS)
def test_case_variants_shown_as_dirty(client, project, path, how):
    """大小写变体（T-091）：未跟踪、被忽略、只在暂存区里的，对应的那条受保护路径都标黄，其他的不受影响。"""
    git(project, "config", "core.excludesFile", (project / ".git" / "no-excludes").as_posix())  # 不用本机的全局忽略规则
    git(project, "rm", "-r", "-q", "--", ".claude")  # 没有 .claude/，在 Windows 上才能建出 .Claude/
    commit_all(project, "drop .claude")
    if how.startswith("ignored"):
        commit_file(project, ".gitignore", f"/{path if how == 'ignored' else path.split('/')[0]}\n")
    assert dirty(get(client, "/api/security/overview")) == set()
    (project / path).parent.mkdir(parents=True, exist_ok=True)
    (project / path).write_text("{}", encoding="utf-8")
    if how == "staged":
        git(project, "add", "--", path)
        (project / path).unlink()
    assert dirty(get(client, "/api/security/overview")) == {VARIANTS[path]}


@pytest.mark.parametrize("path", ["AGENTS.override.md", "CLAUDE.local.md", "GEMINI.md", ".gemini/settings.json"])
def test_new_protected_paths_only_at_root(client, project, path):
    """T-091 新增的四项：根目录下的标黄，子目录里的同名文件不受影响。"""
    (project / "docs" / path).parent.mkdir(parents=True)
    (project / "docs" / path).write_text("x", encoding="utf-8")
    assert dirty(get(client, "/api/security/overview")) == set()
    (project / path).parent.mkdir(exist_ok=True)
    (project / path).write_text("x", encoding="utf-8")
    assert dirty(get(client, "/api/security/overview")) == {".gemini/" if path.startswith(".gemini") else path}


def test_guard_still_uses_the_extracted_check(project, dbp, nexus_data, monkeypatch):
    """_guard 改为调用 protected_changes：传入的是 Settings 里的受保护路径，结果原样写进停下的原因。"""
    seen = []
    monkeypatch.setattr(scheduler, "protected_changes", lambda g, paths: seen.append(tuple(paths)) or ["假的改动"])
    auto = Auto(project, dbp, nexus_data, interval=None)
    try:
        s = load_settings(project)
        assert auto._guard(s) is None and seen == [s.protected] and "假的改动" in auto.status()["halt"]
    finally:
        auto.close()


@pytest.mark.parametrize("text, problem", [
    (None, "HEAD 里没有 .nexus/auto.toml"),
    ("[auto\nprotected = 1\n", "解析失败"),
    ('[auto]\nprotected = ["../outside"]\n', "解析失败"),
    ('[auto]\nprotected = [":(glob)*"]\n', "解析失败"),
    ('auto = 3\n', "解析失败"),
    (b"\xff\xfe", "解析失败"),
])
def test_auto_toml_unreadable_falls_back_to_base(client, project, text, problem):
    path = project / ".nexus" / "auto.toml"
    if text is None:
        git(project, "rm", "-q", "--", ".nexus/auto.toml")
    elif isinstance(text, bytes):
        path.write_bytes(text)
    else:
        path.write_text(text, encoding="utf-8")
    commit_all(project, "break auto.toml")
    o = get(client, "/api/security/overview")
    assert [p["path"] for p in o["protected"]] == list(scheduler.BASE)
    assert {p["source"] for p in o["protected"]} == {"写死"}
    assert len(o["problems"]) == 1 and problem in o["problems"][0] and "只显示代码里写死的受保护路径" in o["problems"][0]


def test_auto_toml_read_from_head_not_worktree(client, project):
    path = project / ".nexus" / "auto.toml"
    path.write_text(path.read_text(encoding="utf-8").replace('protected = ["templates/auto/"]', 'protected = ["more/"]'),
                    encoding="utf-8")
    o = get(client, "/api/security/overview")
    assert [p["path"] for p in o["protected"]] == PATHS and dirty(o) == {".nexus/auto.toml"}


def test_git_failures_are_reported_not_500(client, monkeypatch):
    real = flow.show

    def broken(git, commit, rel):
        if rel == security.AUTO:
            raise NexusError("git show 执行失败：坏了")
        return real(git, commit, rel)

    def fail(*args):
        raise NexusError("git status 执行失败：锁住了")

    monkeypatch.setattr(flow, "show", broken)
    monkeypatch.setattr(scheduler, "protected_changes", fail)
    o = get(client, "/api/security/overview")
    # 状态只有「未改动 / 有未提交改动」两种：检查失败和 _guard 一样按有改动处理（不误报为未改动），原因写进 problems
    assert [p["path"] for p in o["protected"]] == list(scheduler.BASE) and set(states(o).values()) == {security.DIRTY}
    assert any("读不到 HEAD 里的 .nexus/auto.toml" in p and "坏了" in p for p in o["problems"])
    assert any("检查受保护路径失败" in p and "锁住了" in p for p in o["problems"])
    c = get(client, "/api/security/confirmed")
    assert c["dirty"] is True and c["text"] == CONFIRMED and any("锁住了" in p for p in c["problems"])


@pytest.mark.parametrize("content, expect", [
    (json.dumps(HOOK, indent=1), "已配置"),
    ("{}", "未找到"),
    (json.dumps({"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": "echo nexus"}]}]}}), "未找到"),
    (json.dumps({"hooks": {"PostToolUse": HOOK["hooks"]["PreToolUse"]}}), "未找到"),
    (json.dumps({"hooks": {"PreToolUse": [{"hooks": [{"type": "prompt", "command": "nexus.hook_guard"}]}]}}), "未找到"),
    (json.dumps({"hooks": {"PreToolUse": {"hooks": "nexus.hook_guard"}}}), "未找到"),
    (json.dumps(["nexus.hook_guard"]), "未找到"),
    ("{not json", "读取失败"),
    (None, "未找到"),
])
def test_hook_guard_status(client, project, content, expect):
    if content is None:
        git(project, "rm", "-q", "--", ".claude/settings.json")
        commit_all(project, "drop settings")
    else:
        commit_file(project, ".claude/settings.json", content)
    o = get(client, "/api/security/overview")
    assert o["hook_guard"] == expect
    assert bool(o["problems"]) == (content is None or expect == "读取失败")
    if expect == "读取失败":
        assert "解析失败" in o["problems"][0]


def test_hook_guard_only_counts_head(client, project):
    commit_file(project, ".claude/settings.json", "{}")
    (project / ".claude" / "settings.json").write_text(json.dumps(HOOK), encoding="utf-8")  # 只改了工作区：不生效
    o = get(client, "/api/security/overview")
    assert o["hook_guard"] == "未找到" and dirty(o) == {".claude/"}


# ---------- 安全事件 ----------

def add_events(dbp, rows):
    with closing(nx.connect(dbp)) as conn:
        for task_id, action, detail in rows:
            conn.execute("INSERT INTO events(task_id, actor, action, detail, created_at) VALUES (?, 'human', ?, ?, ?)",
                         (task_id, action, detail, "2026-12-01T08:00:00+00:00"))


def test_events_filtered_newest_first_and_capped(client, dbp):
    tid = nx.create_task(dbp, "任务", "规格", actor=nx.HUMAN)
    kinds = ["tamper", "claim", "done_unverified", "done", "agent_limit", "review_pass"]
    add_events(dbp, [(None if kinds[i % 6] == "agent_limit" else tid, kinds[i % 6], f"d{i}") for i in range(90)])
    events = get(client, "/api/security/overview")["events"]  # 安全相关的一共 45 条，只返回最近 30 条
    assert len(events) == security.EVENT_LIMIT == 30
    assert {e["type"] for e in events} == {"tamper", "done_unverified", "agent_limit"}
    numbers = [int(e["detail"][1:]) for e in events]
    assert numbers == sorted(numbers, reverse=True) and numbers[0] == 88 and numbers[-1] == 30
    first = events[0]
    assert set(first) == {"time", "task", "task_id", "type", "detail", "via"} and first["via"] is None and first["time"].startswith("2026-12-01")
    assert all((e["task"], e["task_id"]) == ((None, None) if e["type"] == "agent_limit" else ("T-001", tid)) for e in events)


def test_events_db_unreadable(project, tmp_path):
    o = security.overview(Git(project), tmp_path / "missing" / "nexus.db")
    assert o["events"] == [] and any("读不到任务库里的安全事件" in p for p in o["problems"])
    assert not (tmp_path / "missing").exists()  # 只读连接不建库也不建目录


# ---------- 已确认决策 ----------

def test_confirmed_text_and_dirty(client, project):
    c = get(client, "/api/security/confirmed")
    assert c == {"text": CONFIRMED, "truncated": False, "dirty": False, "problems": []}
    path = project / ".nexus" / "CONFIRMED.md"
    path.write_text(CONFIRMED + "- 未提交的一条\n", encoding="utf-8", newline="\n")
    c = get(client, "/api/security/confirmed")
    assert c["dirty"] is True and c["text"] == CONFIRMED  # 只显示 HEAD 里的内容
    git(project, "add", ".nexus/CONFIRMED.md")
    path.write_text(CONFIRMED, encoding="utf-8", newline="\n")
    assert get(client, "/api/security/confirmed")["dirty"] is True  # 只暂存、工作区还原：仍然没提交
    git(project, "restore", "--staged", "--", ".nexus/CONFIRMED.md")
    git(project, "update-index", "--assume-unchanged", ".nexus/CONFIRMED.md")
    path.write_text("改了", encoding="utf-8")
    assert get(client, "/api/security/confirmed")["dirty"] is True


def test_confirmed_truncated_on_char_boundary(client, project):
    line = "- T-123：确认的决策内容\n"
    full = line * (security.MAX_BYTES // len(line.encode("utf-8")) + 50)
    commit_file(project, ".nexus/CONFIRMED.md", full)
    c = get(client, "/api/security/confirmed")
    size = len(c["text"].encode("utf-8"))
    assert c["truncated"] is True and security.MAX_BYTES - 4 < size <= security.MAX_BYTES
    assert full.startswith(c["text"]) and "\ufffd" not in c["text"] and c["dirty"] is False
    exact = "a" * security.MAX_BYTES
    commit_file(project, ".nexus/CONFIRMED.md", exact)
    c = get(client, "/api/security/confirmed")
    assert c["truncated"] is False and c["text"] == exact


def test_confirmed_missing_in_head(client, project):
    git(project, "rm", "-q", "--", ".nexus/CONFIRMED.md")
    commit_all(project, "drop confirmed")
    c = get(client, "/api/security/confirmed")
    assert c["text"] == "" and c["truncated"] is False and c["dirty"] is False
    assert c["problems"] == ["HEAD 里没有 .nexus/CONFIRMED.md"]


# ---------- 没有副作用 ----------

def test_endpoints_have_no_side_effects(client, project, dbp, nexus_data):
    """开着自动流转、受保护路径有改动时调用两个接口：开关、停下原因、事件数、git status 和索引文件都不变。"""
    tid = nx.create_task(dbp, "任务", "规格", actor=nx.HUMAN)
    add_events(dbp, [(tid, "tamper", "x")])
    auto = Auto(project, dbp, nexus_data, interval=None)
    try:
        auto.enable(True)
        (project / ".claude" / "settings.json").write_text("{}", encoding="utf-8")
        (project / ".nexus" / "CONFIRMED.md").write_text("改了", encoding="utf-8")
        later = time.time() + 100  # 让普通的 git status 想刷新索引
        os.utime(project / "app.py", (later, later))
        index = project / ".git" / "index"

        def snapshot():
            with nx._read(dbp) as conn:
                events = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            st = auto.status()
            return (st["enabled"], st["halt"], events, index.read_bytes(), index.stat().st_mtime_ns,
                    sorted(p.name for p in (project / ".git").iterdir()))

        before = snapshot()
        status = git(project, "--no-optional-locks", "status", "--porcelain=v1", "--ignored", "--untracked-files=all")
        for _ in range(2):
            assert dirty(get(client, "/api/security/overview")) == {".claude/", ".nexus/CONFIRMED.md"}
            assert get(client, "/api/security/confirmed")["dirty"] is True
        assert snapshot() == before and before[:2] == (True, "")
        assert git(project, "--no-optional-locks", "status", "--porcelain=v1", "--ignored", "--untracked-files=all") == status
        assert auto._guard(load_settings(project)) is None  # 同样的改动，_guard 会停下：接口只是没有去停
        assert auto.status()["enabled"] is False
    finally:
        auto.close()
