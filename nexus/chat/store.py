"""群消息存储：.nexus/chat/<群名>.jsonl，一行一条；以及 @ 解析（SPEC 第 12 节）。"""

from __future__ import annotations

import json
import re
import threading
from datetime import datetime, timezone
from pathlib import Path

from nexus.chat.config import ChatConfig, number

HUMAN, SYSTEM = "me", "system"
CODE_BLOCK = re.compile(r"```.*?(```|$)|`[^`\n]*`", re.S)
ORDER = ("claude", "codex", "agy", "text")  # @所有人 的固定顺序：按成员使用的 CLI（format），与键名和配置顺序无关
NUMBERS = ("reply_to", "rank", "duration_ms")  # 历史记录里的数值字段：必须是 0 到 2^53-1 的整数


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def parse_mentions(text: str, cfg: ChatConfig) -> list[str]:
    """返回被 @ 的成员 key（接力按这个顺序）：有 @所有人 时是全部成员、按 CLI 的固定顺序（与写法、位置和键名无关）；
    否则按点名的先后顺序。代码块里的 @ 不算。"""
    names = {a.lower(): [k] for k, m in cfg.members.items() for a in m.aliases}
    everyone = sorted(cfg.members, key=lambda k: ORDER.index(cfg.members[k].format))
    names.update({a.lower(): everyone for a in cfg.everyone})
    pattern = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
    found = re.finditer(rf"@({pattern})(?![A-Za-z0-9_])", CODE_BLOCK.sub(" ", text), re.I)
    hits = [names[m.group(1).lower()] for m in found]
    return everyone if any(h is everyone for h in hits) else list(dict.fromkeys(k for keys in hits for k in keys))


def clean(m) -> dict | None:
    """历史记录在项目目录或群工作目录里，可能被改：id 不是 0 到 2^53-1 的整数的行跳过；其他数值字段不合格就改成 None；
    用量只留合格的值（token 数是同样范围的整数，费用 cost_usd 是有限的非负数）。校验都用 config.number。"""
    if not (isinstance(m, dict) and number(m.get("id")) is not None):
        return None
    m = {k: number(v) if k in NUMBERS else v for k, v in m.items() if k not in ("via", "model") or isinstance(v, str)}  # via：代人发送的专用密钥的名字（T-135）；model：回复用的模型名（T-143）
    if "usage" in m:
        m["usage"] = {k: v for k, v in (m["usage"] if isinstance(m["usage"], dict) else {}).items()
                      if number(v, real=k == "cost_usd") is not None}
    return m


class Store:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.Lock()
        self.messages: list[dict] = []
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                try:
                    msg = clean(json.loads(line))
                except json.JSONDecodeError:
                    continue  # 跳过写坏的行，不让整个群打不开
                if msg and (not self.messages or msg["id"] > self.messages[-1]["id"]):
                    self.messages.append(msg)

    def append(self, sender: str, text: str, mentions: list[str] | None = None,
               reply_to: int | None = None, attach=None, **extra) -> dict:
        """attach(消息 id) → 附件文件名列表：在锁内、写入这一行之前保存附件；保存失败时这条消息不写入。"""
        with self.lock:
            mid = (self.messages[-1]["id"] + 1) if self.messages else 1
            if attach:
                extra["images"] = attach(mid)
            msg = {"id": mid, "from": sender,
                   "mentions": mentions or [], "text": text, "timestamp": now(), "reply_to": reply_to, **extra}
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(msg, ensure_ascii=False) + "\n")
            self.messages.append(msg)
            return msg

    def all(self) -> list[dict]:
        with self.lock:
            return list(self.messages)

    def get(self, msg_id: int | None) -> dict | None:
        return next((m for m in self.all() if m["id"] == msg_id), None)

    def ai_streak(self, ai: set[str]) -> int:
        """人最后一次发言之后，AI 连续发了几条（系统消息不算）。"""
        count = 0
        for m in reversed(self.all()):
            if m["from"] == HUMAN:
                break
            count += m["from"] in ai
        return count
