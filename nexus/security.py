"""安全页只读接口（T-049）：防线状态、已确认决策、安全事件。

git 调用沿用 T-047 的 ReviewGit（--no-optional-locks、GIT_TERMINAL_PROMPT=0、core.hooksPath 指向空、不写索引）；配置一律读
已提交的版本（nexus/flow.py 的 show，规则提交见 flow.rules），工作区里没提交的改动不生效。受保护路径的改动和自动流转用同一个判断
（scheduler.changes），但这里只读：不关开关、不写事件、不改任何状态。查询失败时写进 problems，不抛 500。
"""

from __future__ import annotations

import json
import sqlite3
import tomllib
from pathlib import Path

from nexus import db, flow, push
from nexus.auto import scheduler
from nexus.db import NexusError
from nexus.diff import ReviewGit
from nexus.gitops import Git

AUTO, SETTINGS, CONFIRMED = flow.AUTO, ".claude/settings.json", ".nexus/CONFIRMED.md"
EVENTS = ("tamper", "done_unverified", "agent_limit", "key_create", "key_grant", "key_revoke", "key_use", "accept",  # 安全相关的事件类型；key_ 开头的和 accept 是专用密钥（T-135、T-136）
          "api_add", "api_edit", "api_key", "api_delete", "api_try", "api_use")  # API 接入（T-140 到 T-142）
EVENT_LIMIT = 30
MAX_BYTES = 200 * 1024  # CONFIRMED.md 超过 200 KB 只返回前 200 KB
HOOK = "nexus.hook_guard"
FIXED, EXTRA = "写死", "auto.toml 追加"
CLEAN, DIRTY = "未改动", "有未提交改动"  # 只有这两种；git 检查失败按有改动处理（同 _guard）
ONLY_BASE = "只显示代码里写死的受保护路径"


def _why(e: Exception) -> str:
    return push._safe(str(e))[-300:]


def _extra(rules: flow.Rules, problems: list[str]) -> list[str]:
    """规则提交里 auto.toml 的 protected 追加项，校验规则同 scheduler.load_settings；读不到或不合格时返回空列表并写明原因。"""
    try:
        raw = flow.show(rules.git, rules.commit, AUTO)
        if raw is None:
            problems.append(f"HEAD 里没有 {AUTO}，{ONLY_BASE}")
            return []
        auto = tomllib.loads(raw.decode("utf-8")).get("auto", {})
        extra = auto.get("protected", []) if isinstance(auto, dict) else None
        if not (isinstance(extra, list) and all(isinstance(p, str) and scheduler.REL.fullmatch(p) for p in extra)):
            raise ValueError("[auto] 或 protected 无效，protected 只能是项目内的相对路径")
        return extra
    except NexusError as e:
        problems.append(f"读不到 HEAD 里的 {AUTO}（{_why(e)}），{ONLY_BASE}")
    except ValueError as e:  # 包括 TOMLDecodeError 和 UnicodeDecodeError
        problems.append(f"HEAD 里的 {AUTO} 解析失败（{_why(e)}），{ONLY_BASE}")
    return []


def _tests(rules: flow.Rules | None) -> dict | None:
    """规则提交里的 [tests] 用不用沙箱（T-122），校验同打开开关时；没有配置返回 None，读不了返回 {"problem": 原因}。页面据此写有没有隔离。"""
    if rules is None:
        return {"problem": "读不到已提交的规则"}
    try:
        tests = scheduler._tests((rules.toml(AUTO) or {}).get("tests"), AUTO)
    except NexusError as e:
        return {"problem": _why(e)}
    return tests and {"sandbox": tests.sandbox, "read": list(tests.read), "outside": list(tests.outside)}


def _covers(path: str, change: str) -> bool:
    """change（protected_changes 的一项）是不是 path 这条受保护路径下的改动；和 protected_changes 一样不区分大小写。"""
    name, base = change.split("（索引标记 ")[0].casefold(), path.rstrip("/").casefold()
    return name == base or name.startswith(base + "/")


def _hook(git: Git, commit: str | None, problems: list[str]) -> str:
    """commit（没有就用 HEAD）里的 .claude/settings.json 有没有调用 nexus.hook_guard 的 PreToolUse 命令 hook；只解析，不执行。"""
    try:
        raw = flow.show(git, commit or git.head(), SETTINGS)
        if raw is None:
            problems.append(f"HEAD 里没有 {SETTINGS}")
            return "未找到"
        data = json.loads(raw.decode("utf-8"))
    except NexusError as e:
        problems.append(f"读不到 HEAD 里的 {SETTINGS}（{_why(e)}）")
        return "读取失败"
    except ValueError as e:
        problems.append(f"HEAD 里的 {SETTINGS} 解析失败（{_why(e)}）")
        return "读取失败"
    hooks = data.get("hooks") if isinstance(data, dict) else None
    entries = hooks.get("PreToolUse") if isinstance(hooks, dict) else None
    groups = [e.get("hooks") for e in entries if isinstance(e, dict)] if isinstance(entries, list) else []
    found = any(isinstance(h, dict) and h.get("type") == "command" and HOOK in str(h.get("command", ""))
                for g in groups if isinstance(g, list) for h in g)
    return "已配置" if found else "未找到"


def _events(dbp: Path, problems: list[str]) -> list[dict]:
    """最近 EVENT_LIMIT 条安全相关事件，新的在前；只读连接，读不了写明原因。"""
    try:
        with db._read(dbp) as conn:
            rows = conn.execute(f"SELECT id, created_at, task_id, action, detail, via FROM events WHERE action IN "
                                f"({','.join('?' * len(EVENTS))}) ORDER BY id DESC LIMIT ?", (*EVENTS, EVENT_LIMIT)).fetchall()
    except sqlite3.Error as e:
        problems.append(f"读不到任务库里的安全事件（{e}）")
        return []
    return [{"time": r["created_at"], "task_id": r["task_id"], "task": None if r["task_id"] is None else db.fmt_id(r["task_id"]),
             "type": r["action"], "detail": r["detail"], "via": r["via"]} for r in rows]


def overview(repo: Git, dbp: Path) -> dict:
    """rules：规则来自哪个提交，以及工作区里没提交、没被采用的配置改动；定不下来（例如 flow.toml 不合格）时为 None，原因在 problems。
    local：有没有 scheduler.LOCAL 这个文件，没有是 None；有的话，自动调用能不能不读它（T-154）。"""
    git, problems, rules = ReviewGit(repo.project), [], None
    try:
        rules = flow.rules(git)
    except NexusError as e:
        problems.append(f"读不到已提交的规则（{_why(e)}），{ONLY_BASE}")
    extra = _extra(rules, problems) if rules else []
    paths = list(dict.fromkeys([*scheduler.BASE, *extra]))
    try:
        changed = scheduler.changes(git, paths)
    except NexusError as e:  # 和 _guard 一样，检查失败按有改动处理（自动流转此时也会停下），原因写进 problems
        changed = None
        problems.append(f"检查受保护路径失败，全部按「{DIRTY}」显示：{_why(e)}")
    protected = [{"path": p, "source": FIXED if p in scheduler.BASE else EXTRA,
                  "state": DIRTY if changed is None or any(_covers(p, c) for c in changed) else CLEAN} for p in paths]
    hook = _hook(git, rules and rules.commit, problems)
    return {"rules": rules and {"commit": rules.commit, "notes": rules.notes()}, "protected": protected, "hook_guard": hook,
            "local": scheduler.doctor.skips_local(git.project) if (git.project / scheduler.LOCAL).is_file() else None,
            "tests": _tests(rules), "events": _events(dbp, problems), "problems": problems}


def ready(auto: scheduler.Auto) -> list[str]:
    """向导第三步（T-154）：自动流转现在为什么不能开工、怎么处理，空的就是能。只读，和打开开关、调起之前用同样的判断。"""
    out = [] if auto.lockfile else [auto.halt]  # 另一个看板实例在负责
    try:
        s = scheduler.load_settings(auto.project)
        out += [] if scheduler.starter.ROLE in s.templates else [scheduler.starter.NO_TEMPLATE]
        if not flow.current(auto.git).worktree:  # 启用了任务目录的，新任务从提交过的版本开始，主目录里的改动不挡开工
            if changed := scheduler.changes(auto.git, s.protected):
                out.append(f"有受保护的文件改了还没处理：{'、'.join(changed[:8])}。{scheduler.attach.advice(auto.git, changed)}")
            elif auto.git.dirty() and not any(t["status"] in db.IN_FLIGHT for t in auto._tasks()):
                out.append("项目里有还没提交的改动，新任务不会开始。请先提交或还原。")
    except (NexusError, sqlite3.Error) as e:
        out.append("未配置自动流转：接入时写的 .nexus/auto.toml 还没有提交，或者不在了。请先提交接入写的文件。" if str(e) == scheduler.restart.UNCONFIGURED else str(e))
    return out or ([] if auto.enabled else [auto.halt or "自动流转的开关关着。"])


def confirmed(repo: Git) -> dict:
    """HEAD 里 CONFIRMED.md 的全文（超过 MAX_BYTES 截断，按 UTF-8 字符边界切）；dirty：工作区相对 HEAD 有没有没提交的改动。"""
    git, problems, text, truncated = ReviewGit(repo.project), [], "", False
    try:
        raw = flow.show(git, git.head(), CONFIRMED)
        if raw is None:
            problems.append(f"HEAD 里没有 {CONFIRMED}")
        else:
            cut = min(len(raw), MAX_BYTES)
            while cut < len(raw) and cut and raw[cut] & 0xC0 == 0x80:  # 不把一个字符切成两半
                cut -= 1
            text, truncated = raw[:cut].decode("utf-8", "replace"), cut < len(raw)
    except NexusError as e:
        problems.append(f"读不到 HEAD 里的 {CONFIRMED}（{_why(e)}）")
    try:
        dirty = bool(scheduler.protected_changes(git, [CONFIRMED]))
    except NexusError as e:  # 同 overview：检查失败按有未提交的修改处理，不误报为干净
        dirty = True
        problems.append(f"检查 {CONFIRMED} 是否有未提交的修改失败，按有修改处理：{_why(e)}")
    return {"text": text, "truncated": truncated, "dirty": dirty, "problems": problems}
