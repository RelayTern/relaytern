"""页面截图用的固定示例数据：接口路径 → 返回内容。全部是编的，不来自任务库、数据目录或真实仓库。

字段和真实接口一致由 tests/test_shots.py 的 test_sample_fields_match_real_api 保证：接口加了、改了、删了字段，那条测试会失败，照着改这里。
时间都写死，页面里的「现在」固定为 NOW。"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

NOW = datetime(2026, 12, 23, 7, 30, tzinfo=timezone.utc)
HEAD, BASE = "9c41d7e2ab5f60318d7fce94b02a6d15e83c7f40", "5e0b83f1c97a42d6b8e35f0c14d9a7620b6f8e13"
LONG_TITLE = ("看板支持把长时间没有响应的自动流转调用按任务、按成员分别汇总，并在任务页、右栏和通知里用同一套文案说明原因、"
              "已经等待的时间以及下一步该由谁处理（含额度用完和看板重启两种情况）")
LONG_NAME = "nexus/static/components/workbench/relay-line/very-long-directory-name-for-wrapping/RelayLineTimeoutSummaryPanel.html"


def ago(minutes: float) -> str:
    return (NOW - timedelta(minutes=minutes)).isoformat(timespec="seconds")


def stamp(minutes: float) -> float:
    return (NOW - timedelta(minutes=minutes)).timestamp()


# ---------- 任务 ----------


def task(tid: int, title: str, status: str, created: float, updated: float, **extra) -> dict:
    return {"id": tid, "title": title, "spec": f"范围：{title}\n验收标准：相关测试通过，页面上能看到结果\n依赖：无", "status": status, "owner": None,
            "implementers": "", "base_commit": None, "has_wip": 0, "review_fp": None, "done_commit": None, "created_at": ago(created),
            "updated_at": ago(updated), "claimed_at": None, "last_seen_at": None, "approve_manifest": None, "stale": False,
            "key": f"T-{tid:03d}", "tamper": False, "tamper_recovered": False, "prepare": False, **extra}  # prepare：示例项目没有启用任务目录（T-107）


def worked(who: str, minutes: float) -> dict:
    return {"implementers": who, "base_commit": BASE, "claimed_at": ago(minutes), "last_seen_at": ago(minutes)}


TASKS = [
    task(101, "任务列表接口按编号排序", "done", 4400, 4200, **worked("claude", 4230), done_commit=BASE),
    task(102, "评审通过后自动运行全量测试", "done", 3100, 2700, **worked("codex", 2750), done_commit=BASE),
    task(103, "设置页增加外观选项", "done", 1700, 1500, **worked("claude", 1540), done_commit=HEAD),
    task(104, LONG_TITLE, "approve", 420, 42, **worked("claude", 58), has_wip=1, review_fp="b7" * 32,
         approve_manifest='{"head": "' + HEAD + '", "files": {"nexus/static/v5.html": "100644 3f"}}'),
    task(105, "群聊里的图片可以放大查看", "todo", 400, 190, **worked("codex", 230), has_wip=1),
    task(106, "Git 页显示每次提交改了几个文件", "todo", 390, 390),
    task(107, "把超时汇总发到 GitHub 提醒", "blocked", 380, 380, waiting_for=["T-104"]),
    task(108, "调研：Windows 服务方式运行看板", "blocked", 370, 300),
]


def events(*rows) -> list[dict]:
    """(几分钟前, 谁, 动作, 原状态, 新状态)"""
    return [{"actor": who, "action": action, "from_status": old, "to_status": new, "created_at": ago(at), "via": None} for at, who, action, old, new in rows]


def passed(created: float, start: float, implementer: str, reviewer: str) -> list[dict]:
    return events((created, "human", "create", None, "todo"), (start, implementer, "claim", "todo", "doing"),
                  (start - 25, implementer, "submit", "doing", "review"), (start - 27, reviewer, "claim", "review", "reviewing"),
                  (start - 34, reviewer, "review_pass", "reviewing", "approve"), (start - 50, "human", "done", "approve", "done"))


TRAILS = {
    "T-101": passed(4400, 4250, "claude", "codex"),
    "T-102": passed(3100, 2750, "codex", "claude"),
    "T-103": passed(1700, 1550, "claude", "codex"),
    "T-104": events((420, "human", "create", None, "todo"), (180, "claude", "claim", "todo", "doing"),
                    (131, "claude", "submit", "doing", "review"), (129, "codex", "claim", "review", "reviewing"),
                    (114, "codex", "review_fail", "reviewing", "todo"), (112, "claude", "claim", "todo", "doing"),
                    (60, "claude", "submit", "doing", "review"), (58, "codex", "claim", "review", "reviewing"),
                    (42, "codex", "review_pass", "reviewing", "approve")),
    "T-105": events((400, "human", "create", None, "todo"), (290, "codex", "claim", "todo", "doing"),
                    (250, "codex", "submit", "doing", "review"), (230, "claude", "claim", "review", "reviewing"),
                    (190, "claude", "review_fail", "reviewing", "todo")),
    "T-106": events((390, "human", "create", None, "todo")),
    "T-107": events((380, "human", "create", None, "blocked")),
    "T-108": events((370, "human", "create", None, "todo"), (300, "human", "block", "todo", "blocked")),
}

FLIGHT = next(t for t in TASKS if t["status"] == "approve")
SUMMARY = ("三个位置现在用同一个函数生成原因文字，任务页、右栏和通知的说法一致；额度用完、看板重启、调用超时各有一条测试。"
           "上一轮指出的两处问题都已修好：等待时间改为从进入当前阶段算起，窄屏下长标题会换行。")
FINDING = "1. 等待时间从创建任务算起，返工后会偏大，应从进入当前阶段算起。\n2. 1280 宽时长标题把右边的按钮挤出可视区域。"
NOTES = [(131, "claude", "summary", "完成汇总面板和三处文案，相关测试通过。"), (114, "codex", "summary", "基本可用，有两处要改。"),
         (114, "codex", "finding", FINDING), (95, "claude", "note", "已定位：计时用了 created_at，改用最近一次状态变化的时间。"),
         (60, "claude", "summary", "按评审意见修改两处，并补了测试。"), (42, "codex", "summary", SUMMARY)]
DETAIL = {
    "task": {k: v for k, v in FLIGHT.items() if k != "prepare"},  # 只有 GET /api/state 返回 prepare
    "notes": [{"id": i, "task_id": 104, "agent": who, "kind": kind, "body": body, "created_at": ago(at)}
              for i, (at, who, kind, body) in enumerate(NOTES, 1)],
    "events": [{"id": i, "task_id": 104, "detail": None, **e} for i, e in enumerate(TRAILS["T-104"], 1)],
    "packet": None,
}

STATE = {
    "me": None,  # 本人登录；用专用密钥登录时是它的名字和授权（T-135）
    "asks": [{"id": 1, "via": "示例助手", "action": "push", "name": "推送", "task": None, "missing": "没有「推送」授权", "at": ago(6)}],  # 等你确认（T-136）
    "tasks": TASKS,
    "agents": [{"name": "claude", "last_seen_at": ago(60), "limited_until": None, "memo": None},
               {"name": "codex", "last_seen_at": ago(12), "limited_until": None, "memo": None},
               {"name": "agy", "last_seen_at": ago(900), "limited_until": ago(-95), "memo": "额度用完"}],
    "in_flight": FLIGHT, "flow": {"worktree": False, "target": "main", "problem": ""}, "project": "D:\\demo\\nexus", "work_root": "D:\\demo", "work_root_file": "D:\\demo-data\\work-root.json",
    "project_name": "nexus", "stale_min": 45, "reply_lang": "zh", "now": ago(0),
}

# ---------- 自动流转 ----------


def window(remaining: float, minutes: float) -> dict:
    return {"remaining": remaining, "reset": ago(-minutes)}


USAGE = {
    "codex": {"windows": {"5h": window(53, 130), "weekly": window(88, 5200)}, "until": None, "at": stamp(3), "checked": stamp(3), "stale": False},
    "agy": {"windows": {"5h": window(100, 260), "weekly": window(0, 95)}, "others": {"Claude and GPT models": {
        "5h": {"remaining": 100, "reset": None}, "weekly": {"remaining": 100, "reset": None}}},
        "until": ago(-95), "at": stamp(4), "checked": stamp(4), "stale": False},
    "claude": {"windows": {"5h": window(72, 190), "weekly": window(37, 2300)}, "at": stamp(42), "checked": stamp(42), "stale": True},
}


def auto_task(rounds: int, logs: list[str], done: bool = False, paused: str = "") -> dict:
    return {"rounds": rounds, "paused": paused, "logs": logs, "done": done}


def split(implementer: str | None, reviewer: str = "auto", can_implement: bool = False, can_review: bool = True, auto_start: bool = False) -> dict:
    return {"implementer": implementer, "reviewer": reviewer, "can_implement": can_implement, "can_review": can_review, "auto_start": auto_start}


AUTO = {
    "enabled": True, "owner": True, "halt": "",
    "tasks": {"T-102": auto_task(1, ["1-claude.log", "1-codex.log", "1-tests.log"], done=True), "T-103": auto_task(1, ["1-claude.log", "1-codex.log"], done=True),
              "T-104": auto_task(2, ["1-claude.log", "1-codex.log", "2-claude.log", "2-codex.log", "2-tests.log"]),
              "T-105": auto_task(3, ["1-claude.log", "1-codex.log", "2-codex.log"], paused="已达自动轮数上限，等你决定（上限 3 轮）")},
    "running": None, "runs": 9, "daily_runs": 20, "max_rounds": 3, "dir": "D:\\demo-data\\auto-runs\\nexus-1a2b3c4d",
    "rules": {"commit": HEAD, "notes": []},
    "global": {"runs": 13, "limit": 50, "problem": "", "file": "D:\\demo-data\\limits.toml", "project_runs": 9,
               "agents": {"claude": [], "codex": [], "agy": []}, "parallel": {"on": False, "problem": ""}},
    "waiting": {}, "usage": USAGE, "api": {a: {"api": False, "problem": ""} for a in ("claude", "codex")}, "same_model": False, "interrupted": None, "interruption": None, "auto_held": None, "check": {"running": False, "stale": False, "result": None},
    "tests": {"T-104": {"task": "T-104", "manifest": "c4" * 32, "command": [".venv/Scripts/python.exe", "-m", "pytest", "-q", "-m", "not slow"],
                        "state": "pass", "code": 0, "passed": 1284, "failed": 0, "seconds": 163.4, "log": "2-tests.log", "reason": "", "at": ago(39), "stale": False,
                        "shots": {"files": ["review-1280.png", "tasks-1280.png", "workbench-1280.png"], "note": ""}}},
    "starts": {"T-106": "claude"}, "first_wait": {}, "candidates": {"T-105": ["codex"], "T-106": ["claude"]}, "limited": {}, "dirs": {},
    "assignments": {"T-104": split("claude", can_review=False), "T-105": split("codex", can_review=False),
                    "T-106": split("claude", "codex", can_implement=True, auto_start=True),
                    "T-107": split(None, can_implement=True), "T-108": split(None, can_implement=True)},
    "missing_commands": [],
}
NOTIFY = {"repo": "demo-team/nexus", "problem": "", "checked": ago(1), "loaded": True, "owner": True}

# ---------- 群聊 ----------


def member(key: str, name: str, color: str, image: str, timeout: int, *command: str) -> dict:
    return {"key": key, "name": name, "color": color, "aliases": [name, key], "image": image, "command": list(command), "timeout": timeout, "avatar": "",
            "model": command[command.index("--model") + 1]}


def message(mid: int, sender: str, minutes: float, text: str, reply_to: int | None = None, mentions: tuple = (), **extra) -> dict:
    return {"id": mid, "from": sender, "mentions": list(mentions), "text": text, "timestamp": ago(minutes), "reply_to": reply_to, **extra, "proposal": None}


PLAN = """T1：汇总超时的自动调用
范围：在任务页和右栏显示哪些调用超时、等了多久
验收标准：.\\.venv\\Scripts\\python -m pytest 通过，覆盖没有超时和多个超时
依赖：无
建议实现者：Claude

T2：把超时汇总发到 GitHub 提醒
范围：沿用现有的提醒通道，正文只写固定文案
验收标准：同一次超时只提醒一次
依赖：T1
建议实现者：Codex"""
LONG_MESSAGE = """我按调用链看了一遍，**超时的原因现在散在三个地方**，说法不一样，所以你在任务页和右栏看到的不是同一句话。

### 现状
1. 任务页读 `paused`，写的是完整原因；
2. 右栏读 `halt`，只有整体停下时才有；
3. 提醒正文用固定文案，按开头匹配，认不出的一律是「其他原因」。

| 位置 | 数据来源 | 看到的文字 |
| --- | --- | --- |
| 任务页 | `tasks[key].paused` | 调用出错，已暂停：codex 评审超过 1800 秒 |
| 右栏 | `halt` | （空） |
| GitHub 提醒 | `notify.fixed()` | CLI 调用出错，详情见看板日志 |

### 建议
- 原因只在一个函数里生成，三处都调用它；
- 等待时间从**进入当前阶段**算起，不从创建任务算起；
- 已经恢复的不再显示，免得看起来像还在等。

```python
def reason(task: dict, now: datetime) -> str:
    since = last_change(task["events"])  # 最近一次状态变化，不是 created_at，返工之后才不会把前几轮的时间也算进来
    return f"{LABEL[task['status']]}已 {elapsed(since, now)}：{task['paused'] or '等待中'}"
```

风险：旧日志里有 https://example.invalid/runs/2026-12-23/very/long/path/without/any/breaks/0123456789abcdef0123456789abcdef0123456789abcdef 这样的长地址，窄屏要能换行。改动只在页面和测试里，不动接口。"""
MESSAGES = [
    message(1, "me", 460, "@所有人 自动流转有时等很久没有反应，任务页和右栏写的原因还不一样，先帮我看看原因。", mentions=("claude", "codex", "agy"), mode="parallel"),
    message(2, "codex", 457, "复现到了：评审调用超过时限后只暂停了任务，右栏没有显示。相关代码在 `scheduler.py` 的 `_launch`。", 1,
            duration_ms=48210, model="gpt-6.3-astra", usage={"input_tokens": 41200, "cached_input_tokens": 30100, "output_tokens": 860}, rank=1),
    message(3, "claude", 455, LONG_MESSAGE, 1, duration_ms=96400, model="claude-opus-5-5", usage={"input_tokens": 58800, "output_tokens": 2140, "cost_usd": 0.41}, rank=2),
    message(4, "system", 454, "Antigravity 调用失败：额度用完，恢复后再试。", 1),
    message(5, "me", 440, "同意，按这个方向拆成可以导入的方案。@Claude", 3, ("claude",), mode="parallel"),
    message(6, "claude", 437, PLAN, 5, duration_ms=38900, model="claude-opus-5-5", usage={"input_tokens": 61000, "output_tokens": 610, "cost_usd": 0.33},
            plan_check={"ok": True, "count": 2}),
    message(7, "me", 30, "T-104 评审通过了，我先看一遍改动。", mode="parallel"),
]
CHAT = {
    "me": None, "group": "main", "kind": "project", "main": "main",
    "groups": [{"id": "main", "name": "main", "kind": "project"},
               {"id": "ui-review", "name": "界面走查", "kind": "project", "created_at": ago(2900)},
               {"id": "reading", "name": "读书和闲聊", "kind": "general", "created_at": ago(9000)}],
    "general": True, "project": "nexus",
    "members": [member("claude", "Claude", "#d97757", "path", 600, "claude", "-p", "--model", "claude-opus-5-5", "--effort", "high"),
                member("codex", "Codex", "#10a37f", "arg", 600, "codex", "exec", "--json", "--model", "gpt-6.3-astra", "-c", "model_reasoning_effort=high", "-"),
                member("agy", "Antigravity", "#4285f4", "none", 180, "agy", "--mode", "plan", "--model", "gemini-4-neon-high")],
    "max_images": 8, "workdir": "D:\\demo\\nexus", "attachments": "D:\\demo-data\\attachments\\nexus-1a2b3c4d\\main", "everyone": ["所有人", "all", "everyone"],
    "messages": MESSAGES, "paused": False, "queue": [], "running": [], "streak": 0, "max": 3, "version": 7,
}

# ---------- 审查 ----------


def line(kind: str, old: int | None, new: int | None, text: str) -> dict:
    return {"kind": kind, "old": old, "new": new, "text": text}


DIFF_LINES = [
    line("hunk", None, None, "@@ -1290,9 +1290,13 @@ function agentMeta(name) {"),
    line("ctx", 1290, 1290, "}"), line("ctx", 1291, 1291, ""),
    line("del", 1292, None, "function waited(task) { return elapsed(task.created_at); }"),
    line("add", None, 1292, "// 等待时间从进入当前阶段算起：返工后不把前几轮的时间也算进来"),
    line("add", None, 1293, "function waited(task, events) {"),
    line("add", None, 1294, "  const last = events.findLast((e) => e.to_status === task.status && e.from_status !== e.to_status);"),
    line("add", None, 1295, "  return last ? elapsed(last.created_at) : \"\";"), line("add", None, 1296, "}"),
    line("ctx", 1293, 1297, ""), line("ctx", 1294, 1298, "function reasonText(task, auto) {"),
    line("del", 1295, None, "  return auto.halt || \"等待中\";"),
    line("add", None, 1299, "  return auto.tasks?.[task.key]?.paused || auto.halt || (task.status === \"approve\" ? \"等你确认\" : \"等待中\");"),
    line("ctx", 1296, 1300, "}"),
]
FILES = [("nexus/static/v5.html", "修改", False, 46, 18), (LONG_NAME, "新增", False, 88, 0), ("tests/test_v5_relay.js", "修改", False, 61, 4),
         ("docs/design/timeout.png", "新增", True, 0, 0), ("docs/old-timeout-notes.md", "删除", False, 0, 37)]
DIFF = {
    "files": [dict(zip(("path", "status", "binary", "added", "removed"), row)) for row in FILES], "problems": [],
    "message": f"feat: {LONG_TITLE} (T-104)", "version": "3fa9c1d27be04586", "key": "T-104", "title": LONG_TITLE, "implementers": "claude",
    "reviewer": "codex", "summary": SUMMARY,
}
DIFF_FILE = {"path": FILES[0][0], "status": "修改", "binary": False, "truncated": False, "lines": DIFF_LINES}
SHOTS = {"before": "T-103", "note": "", "shots": [  # 画面对比默认收起，不会去读图片
    {"name": "review-1280.png", "status": "changed"}, {"name": "tasks-1280.png", "status": "same"}, {"name": "workbench-1280.png", "status": "new"}]}

# ---------- Git、安全、项目 ----------

SUBJECTS = ["feat: 设置页增加外观选项 (T-103)", "chore: 调整自动流转的每日上限", "feat: 评审通过后自动运行全量测试 (T-102)", "fix: 修复换行符不同时完成核对误报",
            "docs: 补充多项目单入口的说明，写清楚总入口、子项目和独立看板三种运行方式各自的端口、数据目录和退出行为，以及同时启动时先后顺序的影响",
            "feat: 任务列表接口按编号排序 (T-101)", "chore: 初始化项目"]
PUSH = {"branch": "main", "remote": "origin", "upstream": "main", "ahead": 2, "behind": 0, "problem": None}
OVERVIEW = {"branch": "main", "upstream": "main", "remote": "origin", "ahead": 2, "behind": 0, "remote_url": "git@github.com:demo-team/nexus.git",
            "auth": "ssh", "dirty": 5, "user_name": "Demo", "user_email": "demo@example.invalid", "head": {"hash": HEAD[:7], "subject": SUBJECTS[0]}, "problems": []}
LOG = {"commits": [{"hash": f"{(HEAD + BASE)[i * 5:i * 5 + 7]}", "subject": s, "author": "Demo", "time": ago(1500 + i * 610), "pushed": i >= 2}
                   for i, s in enumerate(SUBJECTS)], "limit": 20, "upstream": "main", "problem": None}
PROTECTED = [".mcp.json", ".codex/", ".claude/", ".agents/", ".nexus/chat.toml", ".nexus/auto.toml", ".nexus/auto/", ".nexus/notify.toml",
             ".nexus/flow.toml", ".nexus/CONFIRMED.md", "AGENTS.md", "CLAUDE.md", "AGENTS.override.md", "CLAUDE.local.md", "GEMINI.md", ".gemini/"]
SECURITY = {
    "rules": {"commit": HEAD, "notes": [".nexus/auto.toml 有未提交改动，用的仍是已提交的版本"]},
    "protected": [{"path": p, "source": "写死", "state": "未改动"} for p in PROTECTED]
    + [{"path": "templates/auto/", "source": "auto.toml 追加", "state": "有未提交改动"}],
    "hook_guard": "已配置", "local": True,
    "tests": {"sandbox": True, "read": [], "outside": []},
    "events": [{"time": ago(95), "task_id": None, "task": None, "type": "agent_limit", "detail": "agy limited_until=2026-12-23T09:05:00+00:00", "via": None},
               {"time": ago(2720), "task_id": 102, "task": "T-102", "type": "tamper", "detail": "verdict=pass", "via": None}],
    "problems": [],
}
CONFIRMED = {"text": "# 已确认的事实与决策\n\n- 2026-12-01：提交和推送只能由人点按钮。\n- 2026-12-10：同一时间只有一个在途任务。\n", "truncated": False, "dirty": False,
             "problems": []}
KEYS = {  # 设置页的专用密钥（T-135），接口不返回密钥原文
    "grants": {"push": "推送", "project": "新建项目", "limits": "改额度和限流", "parallel": "改并行开关", "board": "重启和关闭看板", "sessions": "删除会话",
               "records": "清空自动流转记录", "accept": "代做人工验收"},
    "keys": [{"id": 1, "name": "示例助手", "grants": ["push"], "created": ago(700)}],
}
CONNECTIONS = {"connections": [  # 设置页的 API 接入（T-140），接口只给密钥的最后 4 位；价格是随便写的
    {"id": 1, "name": "公司账号", "cli": "claude", "model": "", "daily_usd": 5.0, "prices": None, "last4": "a1B2", "created": ago(600), "problem": "", "base_url": ""},
    {"id": 2, "name": "个人 OpenAI", "cli": "codex", "model": "example-model", "daily_usd": 2.5, "prices": {"input": 1.0, "cached": 0.1, "output": 8.0}, "last4": "x9Yz",
     "created": ago(500), "problem": "", "base_url": ""},
    {"id": 3, "name": "本机模型", "cli": "claude", "model": "example-local", "daily_usd": 1.0, "prices": {"input": 0.0001, "cached": 0.0001, "output": 0.0001}, "last4": "",
     "created": ago(400), "problem": "", "base_url": "http://127.0.0.1:11434"}]}  # 填了接口地址的（T-143）


def project(name: str, status: str, label: str, reason: str = "", **extra) -> dict:
    return {"name": name, "path": f"D:\\demo\\{name}", "status": status, "label": label, "reason": reason, **extra}


HUB = {
    "hub": {"name": "nexus", "path": "D:\\demo\\nexus"},
    "projects": [project("shop", "running", "运行中"),
                 project("notes", "stopped", "已停止", "看板子进程已退出（退出码 1）", log=["RelayTern 看板启动失败：计数文件读不了", "请检查后重新启动"]),
                 project("sandbox", "unattached", "未接入", "还没有接入 RelayTern：点「添加项目」接入，或者用下面的命令接入，稍后会自动启动",
                         attach='python -m nexus.tools.attach "D:\\demo\\sandbox"')],
    "error": "", "launched": True, "boot": "18c0a1b2c3d4e5f6",
}
DOCTOR = {"running": False, "result": {  # 设置页的环境检查（T-145）
    "ok": True, "text": "结论：可以用 RelayTern。另外请看一下这几项：Antigravity CLI 登录。", "at": ago(4),
    "items": [{"name": name, "state": state, "text": text} for name, state, text in (
        ("Windows", "通过", "版本 10.0.26300"), ("Python", "通过", "版本 3.13.1"), ("Git 命令", "通过", "版本 2.52.0，位置 D:\\apps\\git\\cmd\\git.exe"),
        ("安装目录", "通过", "D:\\demo\\nexus 是 Git 仓库根目录"), ("数据目录", "通过", "D:\\demo-data"), ("看板端口", "通过", "8700，RelayTern 看板正在使用它"),
        ("Claude Code", "通过", "版本 2.1.300，位置 %USERPROFILE%\\bin\\claude.exe"), ("Claude Code 登录", "通过", "已登录"),
        ("Codex CLI", "通过", "版本 0.180.0，位置 %USERPROFILE%\\bin\\codex.exe"), ("Codex CLI 登录", "通过", "已登录"),
        ("Antigravity CLI", "通过", "版本 1.5.23，位置 %USERPROFILE%\\bin\\agy.exe"),
        ("Antigravity CLI 登录", "无法确认", "没能从这个版本的 --help 里确认有查询登录状态的命令；没登录过的话，请自己在终端登录：agy（第一次运行时按提示登录）"),
        ("跨厂商评审", "通过", "能用的命令行工具有 3 家（Claude Code、Codex CLI、Antigravity CLI）；其中登录状态无法确认的，请自己确认已经登录"))]}}
SHOP_TASK = task(12, "商品页支持批量改价", "approve", 800, 75, **worked("codex", 90), has_wip=1)
SHOP_STATE = {**STATE, "tasks": [SHOP_TASK, task(13, "改价记录可以导出", "blocked", 790, 790, waiting_for=["T-012"])], "in_flight": SHOP_TASK, "project": "D:\\demo\\shop", "project_name": "shop"}
SHOP_AUTO = {**AUTO, "tasks": {"T-012": auto_task(1, ["1-claude.log", "1-codex.log"])}, "runs": 4, "starts": {}, "candidates": {},
             "tests": {"T-012": {**AUTO["tests"]["T-104"], "task": "T-012", "log": "1-tests.log", "passed": 212, "seconds": 21.6}},
             "assignments": {"T-012": split("codex", can_review=False), "T-013": split(None, can_implement=True)}, "dir": "D:\\demo-data\\auto-runs\\shop-5e6f7a8b",
             "global": {**AUTO["global"], "project_runs": 4}}
del SHOP_AUTO["missing_commands"]  # 真实接口只在有可以自动开工的任务时返回这一项

ROUTES = {
    "/api/state": STATE, "/api/trails": TRAILS, "/api/tasks/T-104": DETAIL, "/api/tasks/104/diff": DIFF, "/api/tasks/104/diff/file": DIFF_FILE, "/api/tasks/104/shots": SHOTS,
    "/api/auto/state": AUTO, "/api/auto/notify": NOTIFY, "/api/chat/state": CHAT, "/api/push/status": PUSH, "/api/git/overview": OVERVIEW,
    "/api/git/log": LOG, "/api/security/overview": SECURITY, "/api/security/confirmed": CONFIRMED, "/api/hub/projects": HUB, "/api/hub/doctor": DOCTOR,
    "/api/auth/keys": KEYS, "/api/connections": CONNECTIONS,
    "/p/shop/api/state": SHOP_STATE, "/p/shop/api/auto/state": SHOP_AUTO,
    "/p/shop/api/auto/ready": {"problems": [], "enabled": True},  # 向导第三步（T-154）
}


# ---------- 任务目录（T-109） ----------
# 上面的示例项目没有启用任务目录。VARIANTS 里的几组只给 tests/test_shots.py 里同名的画面用，各换掉几个接口。同一时间只有一个在途任务，
# 所以「正在任务目录里做」和「已提交未合并」分在两组；两组里都有可以准备的和待清理的。同步的三组见后面。

LONG_MAIN = "D:\\demo\\customer-projects-2026\\a-very-long-directory-name-without-any-spaces-to-check-wrapping-in-cards\\nexus-multi-agent-workbench"


def task_dir(key: str) -> dict:
    return {"path": f"{LONG_MAIN}-wt\\{key}", "branch": f"task/{key}", "wait": "", "main": []}


def revise(tid: int, **changes) -> dict:
    return {**next(t for t in TASKS if t["id"] == tid), **changes}


def behind(count: int = 0, *rules: str, can: bool = False) -> dict:  # 目标分支比任务新多少（T-113）：没完成、有任务目录的任务才有
    return {"count": count, "rules": list(rules), "problem": "", "held": False, "can": can}


def with_dirs(tasks: list[dict]) -> dict:
    return {**STATE, "tasks": tasks, "in_flight": next(t for t in tasks if t["status"] in ("doing", "review", "approve")), "project": LONG_MAIN,
            "flow": {"worktree": True, "target": "main", "problem": ""}}


OLD, READY = [revise(101), revise(102)], revise(106, prepare=True)
CLEAN = revise(103, merge={"step": "clean", "text": f"已完成，待清理：任务目录 {task_dir('T-103')['path']}，分支 task/T-103"})
COMMITTED = revise(104, merge={"step": "committed", "text": f"已提交到任务分支 task/T-104（{HEAD[:12]}），还没有合并到 main"}, behind=behind())
DOING = task(109, "任务在自己的目录里做，路径很长时也不撑破卡片", "doing", 60, 25, **worked("claude", 25), behind=behind())
NEXT = task(107, "把超时汇总发到 GitHub 提醒", "todo", 380, 28, prepare=True)
DOING_TRAILS = {"T-103": TRAILS["T-103"], "T-107": events((380, "human", "create", None, "todo")),
                "T-109": events((60, "human", "create", None, "todo"), (25, "claude", "claim", "todo", "doing"))}
VARIANTS = {
    "taskdir": {
        "/api/state": with_dirs([CLEAN, NEXT, DOING]),  # 只放三条，一张图里能同时看到三种状态
        "/api/trails": DOING_TRAILS,
        "/api/tasks/T-109": {"task": {k: v for k, v in DOING.items() if k not in ("prepare", "behind")}, "notes": [], "packet": None,
                             "events": [{"id": i, "task_id": 109, "detail": None, **e} for i, e in enumerate(DOING_TRAILS["T-109"], 1)]},
        "/api/auto/state": {**AUTO, "tasks": {"T-103": AUTO["tasks"]["T-103"]}, "tests": {}, "starts": {"T-107": None}, "candidates": {}, "dirs": {"T-109": task_dir("T-109")},
                            "assignments": {"T-107": AUTO["assignments"]["T-107"], "T-109": split("claude", "codex")}},
    },
    "merging": {
        "/api/state": with_dirs([*OLD, CLEAN, COMMITTED, revise(105), READY, revise(107), revise(108)]),
        "/api/auto/state": {**AUTO, "dirs": {"T-104": task_dir("T-104")}},
    },
}

# ---------- 同步目标分支（T-114） ----------
# 三组示例：可以同步规则（一个待评审、一个待领取）；提交并同步要人选择；同步有冲突。后两组由页面自己点按钮走到那一步。

LONG_RULE = ".nexus/auto/rules-for-agents-with-a-very-long-directory-name-without-spaces/" + "implementation-and-review-guidelines-for-every-task.md"
CHANGED = [LONG_RULE, ".nexus/CONFIRMED.md", "SPEC.md"]
WAITING = task(109, "任务做到一半，目标分支上有了新裁定", "review", 90, 25, **worked("claude", 60), has_wip=1, behind=behind(3, *CHANGED, can=True))
LATER = revise(105, behind=behind(1, "AGENTS.md", can=True))
WAITING_TRAILS = {"T-103": TRAILS["T-103"], "T-105": TRAILS["T-105"], "T-109": events((90, "human", "create", None, "todo"), (60, "claude", "claim", "todo", "doing"), (25, "claude", "submit", "doing", "review"))}


def commit_preview(result: str, committed: bool, **more) -> dict:
    """确认框的内容（GET commit-preview），sync 是同步的结论。"""
    return {"files": [] if committed else [{"path": path, "status": status} for path, status, *_ in FILES], "task_md": True, "message": f"feat: {LONG_TITLE} (T-104)",
            "problems": [], "tests": None if committed else AUTO["tests"]["T-104"], "committed": committed, "confirm_tests": False,
            "merge": {"target": "main", "problems": [f"目标分支 main 现在是 {HEAD[:12]}，不是这个任务的同步点 {BASE[:12]}（多半是任务开始或上次同步以后又有了新提交）："
                                                     "请先「同步」，把 main 的新提交合进任务分支，再按结论重新测试或重新评审"]},
            "sync": {"target": "main", "sync": BASE, "commit": HEAD, "count": 3, "ours": [f[0] for f in FILES], "theirs": CHANGED, "both": [], "rules": [], "merged": False,
                     "ours_merge": False, "result": result, "then": "test", "choices": {}, "problem": "", **more}}


CLASH = [LONG_NAME, "nexus/static/v5.html"]
CHOICES = {"unrelated": "unrelated-3fa9c1d27be04586", "review": "review-81d0c47a9be25f36"}
CONFLICT = commit_preview("review", True, theirs=CLASH, both=CLASH)
AHEAD = {**AUTO, "dirs": {key: task_dir(key) for key in ("T-104", "T-105")}}
VARIANTS |= {
    "syncrules": {
        "/api/state": with_dirs([CLEAN, WAITING, LATER]), "/api/trails": WAITING_TRAILS,
        "/api/tasks/T-109": {"task": {k: v for k, v in WAITING.items() if k not in ("prepare", "behind")}, "notes": [], "packet": None,
                             "events": [{"id": i, "task_id": 109, "detail": None, **e} for i, e in enumerate(WAITING_TRAILS["T-109"], 1)]},
        "/api/auto/state": {**AUTO, "tasks": {}, "tests": {}, "starts": {}, "dirs": {key: task_dir(key) for key in ("T-105", "T-109")},
                            "candidates": {"T-105": ["codex"], "T-109": ["codex"]},
                            "assignments": {"T-105": AUTO["assignments"]["T-105"], "T-109": split("claude", "codex")}},
    },
    "choice": {
        "/api/state": with_dirs([CLEAN, revise(104, behind=behind(3, *CHANGED))]), "/api/auto/state": AHEAD,
        "/api/tasks/104/commit-preview": commit_preview("choose", False, rules=[".nexus/CONFIRMED.md", "SPEC.md"], choices=CHOICES),
    },
    "conflict": {
        "/api/state": with_dirs([CLEAN, {**COMMITTED, "behind": behind(3)}, LATER]), "/api/auto/state": AHEAD, "/api/tasks/104/commit-preview": CONFLICT,
    },
}
POSTS = {  # 画面 → 截图时允许发的写请求和它的回应；别的一律拒绝
    "conflict": {"/api/tasks/104/sync": {**{k: v for k, v in CONFLICT["sync"].items() if k != "problem"}, "result": "conflict", "done": False,
                                         "task": {k: v for k, v in FLIGHT.items() if k not in ("prepare", "key", "stale", "tamper", "tamper_recovered")}, "conflicts": CLASH, "behind": 0}},
}


# ---------- 首次使用向导（T-147） ----------
# 四步各一个画面，换掉几个接口：检查没通过、还没有能用的项目、等人点「我已完成」、还没有任务。


def checked(ok: bool, text: str, **changed) -> dict:  # changed：换掉环境检查里的几项 → (状态, 说明)
    items = [{**i, **(dict(zip(("state", "text"), changed[i["name"]])) if i["name"] in changed else {})} for i in DOCTOR["result"]["items"]]
    return {"running": False, "result": {**DOCTOR["result"], "ok": ok, "text": text, "items": items}}


BLANK = project("shop", "running", "运行中", path=LONG_MAIN)
BLANK_ROUTES = {"/api/hub/projects": {**HUB, "projects": [BLANK]}, "/p/shop/api/state": {**SHOP_STATE, "tasks": [], "in_flight": None, "project": LONG_MAIN}}
GUIDES = {
    "guide-check": {
        "/api/hub/projects": {**HUB, "projects": []},
        "/api/hub/doctor": checked(False, "结论：现在还不能用 RelayTern。请先处理上面标「不通过」的几项：Codex CLI、跨厂商评审。", **{
            "Codex CLI": ("不通过", "没有找到 codex，请按官方说明安装"), "Codex CLI 登录": ("无法确认", "先装好 Codex CLI 再检查"),
            "Antigravity CLI": ("不通过", "没有找到 agy，请按官方说明安装"), "跨厂商评审": ("不通过", "能用的命令行工具只有 1 家（Claude Code），至少要两家")}),
    },
    "guide-add": {"/api/hub/projects": {**HUB, "projects": [{**HUB["projects"][1], "path": LONG_MAIN}, HUB["projects"][2]]}},
    "guide-trust": BLANK_ROUTES, "guide-first": BLANK_ROUTES,
}
STORAGE = {"guide-first": {"nexus:v5:guide": json.dumps({"skipped": False, "trusted": [LONG_MAIN]})}}  # 画面 → 浏览器里另外存着的：点过「我已完成」


def sample_name(page: str) -> str:
    """英文画面用哪个中文画面的示例数据：git-en 用 git，guidecheck-en 用 guide-check（图片的文件名里语言前面不能再有「-」）。"""
    base = page.removesuffix("-en")
    return next((name for name in GUIDES if name.replace("-", "") == base), base)


def respond(path: str, query: dict[str, str], page: str = ""):
    """GET 接口的返回内容；没有准备的地址返回 None。page：正在截哪个画面，VARIANTS 和 GUIDES 里有的用那一组；英文界面的画面（-en 结尾）和中文的用同一组。"""
    data = (VARIANTS | GUIDES).get(sample_name(page), {}).get(path, ROUTES.get(path))
    if path == "/api/chat/state":  # 看板用最大的 after 只取群列表，群聊页取全部消息
        return {**data, "messages": [m for m in data["messages"] if m["id"] > int(query.get("after", "0"))]}
    if path == "/api/tasks/104/diff/file":
        return data if query.get("path") == data["path"] else None
    return data
