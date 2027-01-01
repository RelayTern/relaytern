"""自动调用的结构化输出。只取模型名称和数值，不把 CLI 回复、错误或凭据写入用量。"""

from nexus import compat
from nexus.chat import agents
from nexus.chat.config import number

FIELDS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")


def actual(out: str) -> str:
    return _model([o for o in agents._json_objects(out) if isinstance(o, dict)])


def _model(events: list[dict]) -> str:
    """命令里没写模型名时，从运行结果里读实际用的（T-155）。Claude Code 写在 init 里；只有结果时看 modelUsage，里面还有后台小任务用的，取输出最多的。
    别的输出里没有，空串。"""
    found = [o.get("model") for o in events if (o.get("type"), o.get("subtype")) == ("system", "init")]
    for used in (u for o in events if isinstance(u := o.get("modelUsage"), dict)):
        found += sorted(used, key=lambda k: isinstance(used[k], dict) and number(used[k].get("outputTokens")) or 0, reverse=True)
    return next((m for m in found if isinstance(m, str) and 0 < len(m) <= 100 and m.isprintable()), "")


def _sum(rows: list[dict]) -> dict:
    """每列单独校验，未知的数值不算作 0。"""
    totals = {}
    for key in FIELDS:
        values = [number(row.get(key)) for row in rows]
        totals[key] = number(sum(values)) if values and None not in values else None
    return totals


def _claude(events: list[dict]) -> dict:
    if totals := compat.claude_tokens(events):
        return totals
    # 失败或超时可能只有部分输出。优先用 result，只有 assistant 时按消息 ID 去重。
    for event in reversed(events):
        if event.get("type") == "result" and isinstance(event.get("usage"), dict):
            return event["usage"]
    messages = {}
    for event in events:
        msg = event.get("message")
        if event.get("type") == "assistant" and isinstance(msg, dict) and isinstance(msg.get("usage"), dict):
            key = msg.get("id")
            messages[key if isinstance(key, str) else len(messages)] = msg["usage"]
    return _sum(list(messages.values()))


def _codex(turn: dict) -> dict:
    """Codex 的总输入包含读缓存，写缓存没有独立计数。"""
    total, cached = number(turn.get("input_tokens")), number(turn.get("cached_input_tokens", 0))
    return {"input_tokens": number(total - cached) if None not in (total, cached) else None, "cache_read_input_tokens": cached,
            "cache_creation_input_tokens": 0, "output_tokens": turn.get("output_tokens")}


def summary(agent: str, model: str, out: str, result: agents.Result | None) -> tuple[str, dict]:
    """成功时保留 invoke 的用量；Claude 群聊用量已合并缓存，需从原始输出取明细。失败时同样解析已收到的 stdout。"""
    events = [o for o in agents._json_objects(out) if isinstance(o, dict)]
    reported = result.usage if result and result.usage else {}
    if agent == "claude":
        counts = _claude(events)
        if not events and reported:
            # 只有汇总结果时不能把含缓存的总输入当成未缓存输入。
            counts = reported if any(k in reported for k in FIELDS[1:3]) else {"output_tokens": reported.get("output_tokens")}
    elif agent == "codex":
        turns = [e["usage"] for e in events if e.get("type") in ("turn.completed", "turn.failed") and isinstance(e.get("usage"), dict)]
        counts = _sum([_codex(t) for t in turns or ([reported] if reported else [])])
    else:
        counts = reported or next((e["usage"] for e in reversed(events) if isinstance(e.get("usage"), dict)), {})
    return model or _model(events), {"success": result is not None, **{k: number(counts.get(k)) for k in FIELDS}}
