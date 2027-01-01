"""Claude Code PreToolUse hook：评审期间禁止修改文件。

对应 SPEC.md 第 11 节（Claude 评审防线）。以 mode=ro 查询 NEXUS_DB（默认 <project>/runtime/nexus.db）。
仅在输入为合法 JSON 且确认该 agent 没有 reviewing 任务时放行。读库失败重试一次，仍失败则拒绝（fail-closed）。
用法：python -m nexus.hook_guard --agent claude --project F:/CGM
"""

import argparse
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path


def _invalid_constant(value: str) -> None:
    raise ValueError(f"JSON 不允许常量 {value}")


def _query(db: Path, agent: str) -> int | None:
    if not db.is_file():
        raise FileNotFoundError("数据库不存在")
    with closing(sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=0.3)) as conn:
        row = conn.execute(
            "SELECT id FROM tasks WHERE status='reviewing' AND owner=? ORDER BY id LIMIT 1", (agent,)
        ).fetchone()
    return int(row[0]) if row else None


def _reviewing_task(db: Path, agent: str) -> int | None:
    try:
        return _query(db, agent)
    except Exception:  # 打开或查询失败只重试一次，第二次异常交给 main 拒绝
        return _query(db, agent)


def main(argv: list[str] | None = None) -> int:
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(prog="nexus.hook_guard")
    parser.add_argument("--agent", required=True)
    parser.add_argument("--project", required=True)
    args = parser.parse_args(argv)
    db = Path(os.environ.get("NEXUS_DB") or Path(args.project) / "runtime" / "nexus.db")
    try:
        json.loads(sys.stdin.buffer.read().decode("utf-8"), parse_constant=_invalid_constant)
        if sys.platform == "win32":  # 避免 SQLite 锁重试的毫秒级 Sleep 被系统时钟粒度放大
            import atexit
            from ctypes import windll
            if windll.winmm.timeBeginPeriod(1) == 0:
                atexit.register(windll.winmm.timeEndPeriod, 1)
        task_id = _reviewing_task(db, args.agent)
        if task_id is None:
            return 0
        reason = f"你正在评审 T-{task_id:03d}，评审者不能修改文件"
    except Exception as e:
        error = " ".join(f"{type(e).__name__}: {e}".splitlines())[:120]
        print(f"nexus hook_guard：禁止改文件，任务库 {db}，错误：{error}", file=sys.stderr)
        reason = f"nexus 读不到任务库（{error}），暂时禁止改文件，请人工检查"
    out = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                  "permissionDecisionReason": reason}}
    print(json.dumps(out))  # ensure_ascii 默认开启，stdout 只含 ASCII，不受控制台编码影响
    return 0


if __name__ == "__main__":
    sys.exit(main())
