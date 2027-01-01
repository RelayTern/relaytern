"""额度用完后自动等待恢复再继续（T-031、T-066）。

- 识别：只认 Claude CLI 自己写的 JSON 结果字段（is_error 为 true、api_error_status 为 429、api_error 为 "usage_limit_reached"），
  agent 写的文字只会出现在 result 里，造不出这几个字段。恢复时间从 result 的「resets 12am (America/New_York)」这类文字解析
  （时区用文字里给出的 IANA 名称；可以带月、日，如「resets Dec 15, 5pm (…)」）；确认是额度用完但解析不出时间，按 5 小时后处理。
  Codex、Antigravity 只认 usage.py 的独立查询，不从对话里推断。查询限流与人工标记分开保存。
- 识别到之后（handle）：把成员标为限流到恢复时间（额度面板的 limited_until，备注是固定的 MEMO）；被它卡在「实现中」（或评审中）
  的任务以固定的 RELEASE 原因释放（与人工释放相同：回到待领取，保留返工状态和工作区改动，也不算连续交还）；
  这次等待只计入该任务的等待次数（计数文件的 quota），同一任务等待超过 MAX_WAITS 次就暂停（TOO_MANY），等人处理、「继续」清零。
- 只释放这次自动调用自己的领取（T-119）：任务期间交还后又被领取（包括同一个 AI 的人工会话），或者核对之后、释放之前有变化，
  都不释放、不计等待次数，暂停该任务（TAKEN）；限流标记照常写。
- 与轮数上限的关系（CONFIRMED.md 2026-12-12 裁定，规格第 4 条「每次都计入该任务的轮数」作废）：等待不计入轮数（max_rounds），
  评审在调起时算的那一轮也退回去；轮数只数真正做完的评审和以交还结束的返工。所以 CGM 的 3 轮配置下，评审 fail 后连续两次
  额度用完，到恢复时间仍自动继续；额度反复用完由 TOO_MANY 兜底。
- 恢复前：调度器选成员时跳过它；没有别的可用成员时只是等待，不暂停（waiting）。到恢复时间限流自然失效，下一次检查自动继续。
- 改用 API 的一家（T-142，nexus/spend.py）不看会员额度和自动标记的限流，只看人设的；今天的费用到了上限时同样只等待，第二天自动继续。
  Claude Code 中途因为 --max-budget-usd 停下时，照上面的办法释放任务、计等待次数，但不标限流。
- 提醒（notify.py）：MEMO 标记、还没到恢复时间的成员各一条「[项目名] Claude 额度用完，预计 HH:MM 恢复」，到时间自动关闭。"""

from __future__ import annotations

import contextlib
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from nexus import db, spend
from nexus.auto import globals as shared, restart, usage
from nexus.chat import agents

MEMOS = (MEMO := "RelayTern 识别到额度用完，自动标记限流", "Nexus 识别到额度用完，自动标记限流")  # 第二个是改名（T-148）以前写的，也认。agents.memo：区分 Nexus 自动标记的和人在额度面板上设的
RELEASE = "额度用完，RelayTern 自动释放（保留返工状态和工作区改动）"  # 释放任务的固定原因（handoff 事件的 detail，actor=human）
HANDOFFS = f"(SELECT COUNT(*) FROM events h WHERE h.task_id = events.task_id AND h.id > events.id AND h.action = 'handoff' AND h.actor <> '{db.HUMAN}' AND NOT EXISTS (SELECT 1 FROM events r WHERE r.task_id = h.task_id AND r.id > h.id AND r.action = 'resume'))"  # 调度器数连续交还（T-155）：只算 AI 自己交还的，人点「继续」（db.recount）以前的不算
ERROR = "调用出错，已暂停"  # 认不出的出错：暂停原因以它开头
TOO_MANY = "因额度用完等待超过 3 次，等你处理"
TAKEN = "额度用完，但任务已被重新领取，请人处理"
MAX_WAITS = 3
FALLBACK = timedelta(hours=5)  # 确认是额度用完、但解析不出恢复时间
LONGEST = timedelta(days=8)  # 解析出的恢复时间离现在超过这么久就不可信，按 FALLBACK 处理
NAMES = {"claude": "Claude", "codex": "Codex", "agy": "Antigravity"}
MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
RESET = re.compile(r"\bresets\s+(?:(?:on\s+)?([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(?:at\s+)?)?"
                   r"(\d{1,2})(?::(\d{2}))?\s*([ap]m)\s*\(([A-Za-z]+(?:[/_+-][A-Za-z0-9]+)*)\)", re.I)


def reset_time(text: str, now: datetime) -> datetime | None:
    """从「resets 12am (America/New_York)」「resets Dec 15, 5:30pm (Europe/London)」这类文字解析恢复时间（带时区）；
    只有钟点时取 now 之后最近的那一次。解析不出、时区不认识或离现在超过 LONGEST 返回 None。"""
    m = RESET.search(text)
    if not m:
        return None
    mon, day, hour, minute, ampm, zone = m.groups()
    try:
        local = now.astimezone(ZoneInfo(zone))
    except (ZoneInfoNotFoundError, ValueError):
        return None
    hour, minute = int(hour), int(minute or 0)
    if not (1 <= hour <= 12 and minute < 60) or (mon and mon.lower() not in MONTHS):
        return None
    hour = hour % 12 + (12 if ampm.lower() == "pm" else 0)
    try:
        if mon:
            at = local.replace(month=MONTHS.index(mon.lower()) + 1, day=int(day), hour=hour, minute=minute, second=0, microsecond=0)
            at = at if at > local else at.replace(year=at.year + 1)
        else:
            at = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
            at = at if at > local else at + timedelta(days=1)  # 同一时区内加一天：钟点不变（夏令时切换也一样）
    except ValueError:  # 2 月 30 日之类
        return None
    return at if at - local <= LONGEST else None


def detect(agent: str, stdout: str, now: datetime | None = None) -> datetime | None:
    """CLI 的输出是额度用完时返回恢复时间（带时区），不是返回 None。只认 Claude 的 JSON 结果字段，不看退出码和 stderr。"""
    if agent != "claude":
        return None
    hit = next((o for o in reversed(agents._json_objects(stdout)) if isinstance(o, dict) and o.get("is_error") is True
                and o.get("api_error_status") == 429 and o.get("api_error") == "usage_limit_reached"), None)
    if hit is None:
        return None
    now = now or datetime.now(timezone.utc)
    return reset_time(str(hit.get("result") or ""), now) or now + FALLBACK


def usage_limit(result, previous):
    """两个窗口都恢复才能继续。缺少重置时间时只等到下次查询。查询失败不清除已知的限流。"""
    now = datetime.now(timezone.utc)
    windows = result.get("windows", {}).values()
    retry = (now + timedelta(seconds=usage.INTERVAL)).isoformat()
    until = [w.get("reset") or retry for w in windows if w.get("remaining") == 0]
    if not windows or any("error" in w for w in windows):
        until.append(previous.get("until"))
    valid = []
    for s in until:
        with contextlib.suppress(TypeError, ValueError):
            if (at := datetime.fromisoformat(s)) > now:
                valid.append(at)
    return max(valid).isoformat() if valid else None


def with_usage(root, limits):
    """全局限流读时合并，保留较晚的截止时间，不覆盖人工备注。"""
    for name in usage.ACTIVE:
        with contextlib.suppress(TypeError, ValueError, OverflowError):
            until = usage.read(root, name).get("until")
            at = datetime.fromisoformat(until)
            if at > datetime.now(timezone.utc) and (name not in limits or at > datetime.fromisoformat(limits[name]["until"]).astimezone()):
                limits[name] = {"until": until, "memo": MEMO, "project": "账号额度"}
    return limits


def active(dbp) -> dict[str, datetime]:
    """只读：Nexus 自动标记（备注是 MEMO）、还没到恢复时间的成员 {名字: 恢复时间（UTC）}。人在面板上改过备注的不算。"""
    with db._read(dbp) as conn:
        rows = conn.execute("SELECT name, limited_until FROM agents WHERE memo IN (?, ?) AND limited_until IS NOT NULL", MEMOS).fetchall()
    now, out = datetime.now(timezone.utc), {}
    for name, until in rows:
        try:
            at = datetime.fromisoformat(until).astimezone(timezone.utc)  # 没有时区的按本机时间（与面板一致）
        except ValueError:
            continue
        if name in NAMES and at > now:
            out[name] = at
    return out


def waiting(dbp, names) -> bool:
    """names 里有成员正因 Nexus 识别到的额度用完而限流，或被别的项目标记了全局限流（H3，含人设的：本项目看不到也清不掉它，
    清空或到期后要能自动继续）：这时没有可用的成员只是等待，不暂停任务。本项目人设的限流照旧暂停。"""
    return bool(set(names) & ({*active(dbp)} | shared.waits(dbp, MEMOS)))


def limited(auto, name: str, api: bool) -> str | None:
    """现在挡住这一家的限流到什么时候。用 API 的只看人设的，不看会员额度和自动标记的（T-142）。"""
    return spend.manual_limit(auto.root, auto.db, name, MEMOS) if api else db.active_limit_until(auto.db, name)


def after(auto, tid: str, role: str, agent: str, problem: str | None, stdout: str, api: bool = False) -> datetime | bool | None:
    """（调用方不持有 auto.cond）CLI 退出后：出错退出、不是人工停止、输出是额度用完时处理它（handle）并返回恢复时间，否则返回 None。
    用 API 的只认 Claude Code 因为 --max-budget-usd 停下，这时返回 True。"""
    with auto.cond:
        if not problem or (auto.running or {}).get("stopped"):
            return None
    if api:
        return spend.capped(stdout) and (handle(auto, tid, role, agent, None) or True)
    until = detect(agent, stdout)
    if agent in usage.ACTIVE and auto.poller:
        with contextlib.suppress(OSError, ValueError, TypeError):
            auto.poller.refresh(agent, force=True)
            with auto.cond:  # 独立查询期间可能发生人工停止或中断记录损坏
                if not auto.lockfile or (auto.running or {}).get("stopped") or not auto._refresh():
                    return None
            at = datetime.fromisoformat(usage.read(auto.root, agent).get("until"))
            if at > datetime.now(timezone.utc):
                until = at
    if until:
        handle(auto, tid, role, agent, until)
    return until


def handle(auto, tid: str, role: str, agent: str, until: datetime | None) -> None:
    """（调用方不持有 auto.cond）额度用完：标记限流（until 为空时不标），释放被它卡住的任务，计入等待次数（不计入轮数），等待超过 MAX_WAITS 次就暂停。
    任务在进行中、但已经不是这次调用的领取时，不释放也不计等待次数，直接暂停。"""
    if until and agent == "claude":  # 其他两家已在共享快照里标记
        with shared.locked(auto.root / "quota-mark.lock"):  # 两个项目可能同时识别到：留较晚的恢复时间
            if (other := shared.limits(auto.root).get(agent, {})).get("memo") in MEMOS:
                until = max(until, datetime.fromisoformat(other["until"]).astimezone())
            db.set_agent_limit(auto.db, agent, until.astimezone(timezone.utc).isoformat(timespec="seconds"), MEMO)
    with db._read(auto.db) as conn:
        row = conn.execute("SELECT status FROM tasks WHERE id = ?", (db.parse_id(tid),)).fetchone()
    taken = False
    if row and row["status"] in ("doing", "reviewing"):
        claim = restart.held(auto, tid, role, agent)
        try:
            if claim:  # 释放的事务里再核对一次：这之后又有变化就拒绝
                db.handoff(auto.db, auto.git, db.HUMAN, tid, RELEASE, expected_claim=claim)
        except db.Moved:
            pass  # 任务目录对不上时不释放：随后的检查会整体停下并写明，恢复原样后由人点「释放并继续」
        except db.NexusError:
            if restart.held(auto, tid, role, agent) == claim:  # 领取没有变化：是别的错误，照常报告
                raise
            claim = None
        taken = claim is None

    def count(st: dict) -> None:
        if taken:
            st["paused"][tid] = TAKEN
        else:
            st["quota"][tid] = st["quota"].get(tid, 0) + 1
        # 评审在调起时已经算了一轮，这次没有评审成：退回去（返工、第一次实现被释放不算交还，同步引起的重新评审不算轮数，本来就都不加）
        if role == "review" and not (auto.running or {}).get("resync"):
            st["rounds"][tid] = max(st["rounds"].get(tid, 0) - 1, 0)
        if not taken and st["quota"][tid] > MAX_WAITS:
            st["paused"][tid] = TOO_MANY

    with auto.cond:
        auto._update(count)
        auto.cond.notify_all()


def _recognized(dbp, name, until):
    """指定评审只等待与当前限流截止时间对应的自动标记，其他项目的人工限流也要暂停。"""
    limit = shared.limits_of(dbp).get(name, {})
    return (limit.get("memo") in MEMOS and limit.get("until") == until
            or active(dbp).get(name) == datetime.fromisoformat(until).astimezone(timezone.utc))


def choose(auto, t, names, commands, kind, label):
    """按候选顺序检查命令、额度和跨项目占用。返回 (成员, 暂停原因)，两者都空时只等待。"""
    pinned = t.get("reviewer")
    skipped, wait, later, quotas = [], None, False, []  # later：有一家今天的 API 费用到了上限，明天继续；quotas：要看限流的
    for name in names:
        use = spend.state(auto.root, name)
        until = limited(auto, name, use["api"])
        quotas += [name] * bool(until or not use["api"])
        if kind != "review" and name == "agy":
            why = "原实现方是 Antigravity：它只能当自动评审方，不能当自动实现方；请人工安排返工"
        elif (name, kind) not in commands:
            why = f".nexus/auto.toml 没有配置 {name} 的 {kind} 命令"
        elif use["problem"]:
            why = use["problem"]
        elif use.get("full"):
            why, later = f"「{use['name']}」今天的费用到了每日上限", True
        elif until:
            if pinned and _recognized(auto.db, name, until):
                return None, ""
            why = f"{name} 被标记限流至 {until}{shared.origin(auto.root, name, until)}"
        elif held := shared.blockers(auto.root, name, auto.dir.name):
            why = f"{name} 正在 {'、'.join(h['project'] + ' ' + h['task'] for h in held)} 工作"
            wait = wait or {"agent": name, "held": held}
        elif (found := agents.locate(name, (auto.project,)))[1] or not found[0]:
            why = found[1] or f"找不到命令 {name}"
        else:
            return name, ""
        skipped.append(why)
    reason = "；".join(skipped) or "都是实现方"
    if pinned and not (wait or later):  # 指定的评审者正忙、到了费用上限时排队，不暂停
        return None, f"指定评审者 {NAMES[pinned]} 不可用（{reason}），请更换评审者或恢复后继续"
    auto.queued = {db.fmt_id(t["id"]): wait} if wait else {}
    return None, "" if wait or later or waiting(auto.db, quotas) else f"没有可用的{label}方（{reason}），等你处理"
