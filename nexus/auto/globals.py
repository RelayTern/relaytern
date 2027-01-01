"""全局额度（H3）：各项目的自动流转共用数据目录里的协调文件（agent 写不到），锁用 scheduler._lock。每个 agent 两个名额，锁是 agents/ 下的
<agent>.lock 和 <agent>.2.lock，占用信息在同名的 .json，只在锁被占着时才相信。默认同时只用一个；人打开开关（agent-parallel.json）后
可以同时被两个不同的项目调起（T-100）。检查和占用名额都在 gate.lock 内。全局每日计数 auto-global.json、全局限流 agent-limits.json：读和读改写
都在各自的 .lock 内（最多等 WAIT 秒），临时文件替换写入；全局上限 limits.toml 每次调起前重读。db 只认 Auto 用 register() 登记过的任务库。"""

from __future__ import annotations
import contextlib
import json
import os
import time
import tomllib
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from nexus.config import AGENTS
from nexus.db import NexusError

DEFAULT, WAIT, SWITCH = 50, 5.0, "agent-parallel.json"
_REGISTRY: dict[str, tuple[Path, str]] = {}  # 任务库路径 → (数据目录, 项目名)
_key = lambda dbp: os.path.normcase(str(Path(dbp).resolve()))  # noqa: E731
_slots = lambda root, agent: [Path(root) / "agents" / f"{agent}{n}.lock" for n in ("", ".2")]  # noqa: E731


def register(dbp, root, project: str) -> None:
    _REGISTRY[_key(dbp)] = (Path(root).resolve(), project)


def _lock(path: Path, wait: float = 0):  # 系统级独占文件锁（返回打开的文件，关闭即释放）；最多等 wait 秒，拿不到返回 None
    from nexus.auto.scheduler import _lock as lock
    deadline = time.monotonic() + wait
    while (f := lock(path)) is None and time.monotonic() < deadline:
        time.sleep(0.05)
    return f


def locked(path: Path):  # 最多等 WAIT 秒，等不到抛 OSError
    if (f := _lock(path, WAIT)) is None:
        raise TimeoutError(f"{WAIT:.0f} 秒内等不到 {path.name}")
    return f


def _read(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:  # 不存在 = 空；其他读不了的返回异常
        return {} if isinstance(e, FileNotFoundError) else e


def _write(path: Path, data) -> None:
    (tmp := path.with_name(path.name + ".tmp")).write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    for i in range(21):  # Windows：别的看板正读着目标文件（agent 的 .json 读不加锁）时替换会被拒绝，稍等重试，最后一次照常抛出
        with contextlib.suppress(PermissionError) if i < 20 else contextlib.nullcontext():
            return os.replace(tmp, path)
        time.sleep(0.05)


def parallel(root) -> tuple[bool, str]:
    """开关「允许同一个 AI 同时做两个项目」：(是否打开, 按关闭处理的原因)。每次用都重读，所以改完对所有项目马上生效。"""
    try:
        data = json.loads((path := Path(root) / SWITCH).read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return False, f"还没有设置过（没有 {path}），按关闭处理"
    except (OSError, ValueError, RecursionError) as e:
        return False, f"{path} 读不了（{e}），按关闭处理；重新点一次开关会改写它"
    if isinstance(data, dict) and set(data) == {"enabled"} and type(data["enabled"]) is bool:
        return data["enabled"], ""
    return False, f"{path} 内容不对，按关闭处理；重新点一次开关会改写它"


def busy(root, agent: str) -> list[dict]:
    """只探测：每个被占着的名额的占用信息（.json 读不了时项目和任务是「？」），空闲为空。锁文件不存在就不建（看板取状态没有副作用）。"""
    held = []
    for path in filter(Path.is_file, _slots(root, agent)):
        with _lock(path) or contextlib.nullcontext() as f:
            if f is None:
                held.append({"project": "？", "task": "？"} | (i if isinstance(i := _read(path.with_suffix(".json")), dict) else {}))
    return held


def blockers(root, agent: str, key: str) -> list[dict]:
    """项目 key（auto-runs 下的目录名）现在不能调起 agent 时，返回占着它的调用；能调起返回空。占用信息读不了时当作同一个项目。"""
    held = busy(root, agent)
    return [] if len(held) == 1 and held[0].get("key", key) != key and parallel(root)[0] else held


def try_hold(root, agent: str, info: dict):
    """占一个名额：占到就把 info（key 是项目）写进旁边的 .json，返回锁文件（关闭即释放）；占不到返回 None。写 .json 出错先释放再抛出。"""
    with _lock(Path(root) / "agents" / "gate.lock", WAIT) or contextlib.nullcontext() as gate:
        if gate is None or blockers(root, agent, info["key"]):
            return None
        for path in _slots(root, agent):
            if (f := _lock(path)) is not None:
                try:
                    _write(path.with_suffix(".json"), info)
                except OSError:  # 不能当成「被别的项目占着」吞掉
                    f.close()
                    raise
                return f


def limit(root) -> tuple[int | None, str]:
    """全局每日上限：(上限, "")；limits.toml 格式不对或值不合法返回 (None, 原因)。"""
    path = Path(root) / "limits.toml"
    try:
        value = tomllib.loads(path.read_text(encoding="utf-8-sig")).get("daily_runs_total")  # 记事本保存的可能带 BOM
    except FileNotFoundError:
        return DEFAULT, ""
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        value = e
    if type(value) is int and 1 <= value <= 1000:
        return value, ""
    return None, f"{path} 格式不对或 daily_runs_total 不合法（{value}，必须是 1 到 1000 的整数）：全局每日上限不确定，所有项目的自动流转都不调起 CLI；请改好"


def _counts(root) -> dict | str:
    """（调用方持有 auto-global.lock）今天的全局计数（换日为 0）；文件读不了或内容异常返回原因。"""
    today, st = date.today().isoformat(), _read(path := Path(root) / "auto-global.json")
    if not (isinstance(st, dict) and (not st or type(st.get("runs")) is int and isinstance(st.get("by_project"), dict))):
        return f"全局计数文件 {path} 读不了或内容异常（{st if isinstance(st, Exception) else '格式不对'}），不调起；请检查它"
    return st if st.get("day") == today else {"day": today, "runs": 0, "by_project": {}}


def take(root, project: str) -> str | None:
    """调起前在全局计数里加 1（加之前检查上限）：成功返回 None，不能调起返回原因。"""
    total, problem = limit(root)
    if problem or (f := _lock(Path(root) / "auto-global.lock", WAIT)) is None:
        return problem or f"{WAIT:.0f} 秒内等不到全局计数锁，这次不调起"
    with f:
        if isinstance(st := _counts(root), str) or st["runs"] >= total:
            return st if isinstance(st, str) else f"今天所有项目合计已调用 {st['runs']} 次，到了全局上限 {total} 次"
        st["runs"] += 1
        st["by_project"][project] = st["by_project"].get(project, 0) + 1
        _write(Path(root) / "auto-global.json", st)


def limits(root, usage: bool = True) -> dict[str, dict]:
    """在锁内读还没过期的全局限流 {agent: {until, memo, project}}，内容异常的条目忽略。usage：合并账号额度的查询结果。"""
    now = datetime.now(timezone.utc)
    if (f := _lock(Path(root) / "agent-limits.lock", WAIT)) is None:  # 等不到锁不当作没有限流：都当作被「？」限流一分钟，任务只等待
        return {a: {"until": (now + timedelta(minutes=1)).isoformat(timespec="seconds"), "project": "？"} for a in AGENTS}
    with f:
        data = _read(Path(root) / "agent-limits.json")
    def alive(v) -> bool:  # 没有时区的按本机时间（与面板一致）
        with contextlib.suppress(TypeError, KeyError, ValueError):
            return datetime.fromisoformat(v["until"]).astimezone() > now
    from nexus.auto.quota import with_usage
    return (with_usage if usage else lambda _, kept: kept)(root, {n: v for n, v in (data.items() if isinstance(data, dict) else ()) if alive(v)})


def set_limit(dbp, name: str, until: str | None, memo: str | None) -> None:
    """db.set_agent_limit 同时写全局限流（until 为空时清掉）；任务库没登记过就什么也不做。"""
    if (reg := _REGISTRY.get(_key(dbp))) is None:
        return
    if (f := _lock(reg[0] / "agent-limits.lock", WAIT)) is None:
        raise NexusError(f"{WAIT:.0f} 秒内等不到全局限流锁，{name} 的全局限流没有写入；请稍后重试。")
    with f:
        d = _read(reg[0] / "agent-limits.json")
        data = {k: v for k, v in (d.items() if isinstance(d, dict) else ()) if k != name}
        _write(reg[0] / "agent-limits.json", data | ({name: {"until": until, "memo": memo, "project": reg[1]}} if until else {}))


def limits_of(dbp) -> dict[str, dict]:  # 登记过的任务库所在数据目录里还没过期的全局限流；没登记过为空
    return limits(reg[0]) if (reg := _REGISTRY.get(_key(dbp))) else {}


def waits(dbp, memos: tuple[str, ...]) -> set[str]:  # 只等待、不暂停的全局限流：额度用完的自动标记（备注在 memos 里），或别的项目标记的
    return {n for n, v in limits_of(dbp).items() if v.get("memo") in memos or v.get("project") != _REGISTRY[_key(dbp)][1]}


def origin(root, name: str, until: str) -> str:  # 限流时间来自全局限流时，写明是哪个项目标记的
    return f"（来自 {v.get('project')}）" if (v := limits(root).get(name)) and v.get("until") == until else ""


def newer(new: dict, old: dict, since: str) -> dict:
    """Claude 额度数字：调用期间（since 起）别的项目写过时，后结束的不一定是后取到的。同一窗口取重置时间晚的，相同时取剩余少的。"""
    if not since or old.get("at", 0) < datetime.fromisoformat(since).timestamp():
        return new
    rank = lambda w: (w.get("reset") or "", -w["remaining"]) if "remaining" in w else ("", -101)  # noqa: E731
    return {**new, "windows": {k: max(w, old["windows"].get(k, {}), key=rank) for k, w in new["windows"].items()}}


def summary(root, project: str, agents) -> dict:
    """看板显示用：全局计数（在锁内读，不等锁）和上限（或原因）、limits.toml 路径、本项目今天的次数、每个 agent 正在做的调用、并行开关。"""
    total, problem = limit(root)
    with (f := _lock(Path(root) / "auto-global.lock")) or contextlib.nullcontext():  # 不等锁：调用方可能持有调度器的锁
        st = _counts(root) if f else "全局计数锁正被占用，暂时读不到全局计数"
    ok = not isinstance(st, str)
    return {"runs": st["runs"] if ok else None, "limit": total, "problem": problem or ("" if ok else st),
            "file": str(Path(root) / "limits.toml"), "project_runs": st["by_project"].get(project, 0) if ok else None,
            "agents": {a: busy(root, a) for a in agents}, "parallel": dict(zip(("on", "problem"), parallel(root)))}
