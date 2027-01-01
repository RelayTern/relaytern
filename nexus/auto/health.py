"""项目体检（T-102，SPEC 第 14 节「体检」）：换一个干净的目录，这个项目的测试还能不能通过。

- 只由人在设置页点「开始体检」触发，和自动调用、全量测试共用运行位（auto.running）；不碰任务库和每日次数，agent 的 MCP 工具里没有入口。
- 在主目录 HEAD 的提交上建体检目录（worktree.create_check），[tests] 从同一个提交读，程序用主目录的，跑完就清理。
  怎么运行、要不要用沙箱和全量测试完全一样（checks.measure，T-122）。
- 结果在 auto-runs/<项目>/check.json（agent 写不到）。cleanup 不为空表示目录可能还在：建目录之前就先写上，看板中途崩溃后也看得到、能重试，
  没清掉之前不能再次体检。建立时发现目录已经在那里，不自动删，由人点「重试清理」；是不是自己建的由 worktree.clean_check 核对。"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
import time
from pathlib import Path

from nexus import db, flow
from nexus.auto import checks, globals as shared
from nexus.db import NexusError

log = logging.getLogger("nexus.auto")
ROLE, FILE, LOG, RUNNING, STOPPED = "check", "check.json", "check.log", "running", "stopped"  # 另外三种结果同全量测试：pass / fail / error
BLANK = {"state": RUNNING, "commit": None, "at": None, "seconds": None, "code": None, "passed": None, "failed": None, "names": [],
         "ignored": [], "leftover": [], "log": None, "reason": "", "cleanup": None}
LIST_MAX, IGNORED = 50, ("ls-files", "-z", "--others", "--ignored", "--exclude-standard", "--directory")  # 用例名、文件名各最多列几项
TRIES, PAUSE, CLOSE_SEC = 5, 1.0, 20  # 清理最多试几次、隔几秒（文件可能还被占着，或正好有人在提交）；看板退出时最多等多久（Auto.close）
NO_TESTS = "已提交的 .nexus/auto.toml 没有配置 [tests]，没有测试可以运行（刚加上的要先提交）"
HALTED, CRASHED = "体检被立即停止，或者看板关闭了，没有结果", "看板在体检中途关闭，没有结果"
_cleaning = threading.Lock()  # 同一时间只有一个「重试清理」
_live = lambda auto: bool(auto.running) and auto.running.get("role") == ROLE  # noqa: E731


def _left(auto, why: str, sure: bool = True) -> dict | None:
    """体检目录或旁边的标记文件还在（或者 sure=False，还没去看）：返回位置和原因；都不在返回 None。"""
    path = Path(os.path.abspath(auto.git.main) + "-wt", "_check")  # 与 worktree 建的位置相同
    there = not sure or any(map(os.path.lexists, (path, path.with_name("_check.nexus"))))
    return {"path": str(path), "reason": why} if there else None


def _load(auto) -> dict:
    """上次的结果，没做过返回空。读不了就写明原因：再体检一次会改写它，目录要是还在，建立时会发现。"""
    data = shared._read(auto.dir / FILE)
    if isinstance(data, dict) and (not data or data.get("state") in (RUNNING, STOPPED, "pass", "fail", "error")):
        return data and {**BLANK, **data}
    return {**BLANK, "state": "error", "reason": f"上次的结果 {auto.dir / FILE} 读不了或内容异常，再体检一次会改写它"}


def _owned(auto) -> None:
    if auto.lockfile is None:
        raise NexusError(auto.halt)  # 另一个看板实例正在负责


def view(auto) -> dict:
    """看板显示用，只读。running 时 result 里只有开始时间；stale 表示 HEAD 已经不是体检的那个提交。"""
    with auto.cond:  # 写结果和让出运行位在同一次持锁里，这里不会读到一半
        live, data, stale = _live(auto), _load(auto), False
    if data and data["state"] == RUNNING and not live and auto.lockfile is not None:
        data.update(state=STOPPED, reason=CRASHED)
    if not live and data and data["commit"]:
        with contextlib.suppress(NexusError):  # 读不到 HEAD：别处会报告
            stale = auto.git.head() != data["commit"]
    return {"running": live, "stale": stale, "result": data or None}


def start(auto) -> dict:
    """「开始体检」：能不能开始当场检查，其余在后台线程里做。自动流转开关关着也能用。"""
    from nexus.auto.scheduler import load_settings
    _owned(auto)
    auto.git.head()  # 没有提交时在这里写明原因
    if not load_settings(auto.project).tests:
        raise NexusError(f"{NO_TESTS}，不能体检。")
    with auto.cond:
        _owned(auto)
        if auto.running:
            raise NexusError("自动调用、全量测试或体检正在运行：请等它结束，或先点「立即停止」。")
        if left := _load(auto).get("cleanup"):
            raise NexusError(f"上次的体检目录 {left['path']} 还没有清掉，请先点「重试清理」。")
        data = {**BLANK, "at": db.now(), "cleanup": _left(auto, f"{CRASHED}，目录可能还在", sure=False)}
        try:
            shared._write(auto.dir / FILE, data)
            (auto.dir / LOG).unlink(missing_ok=True)
        except OSError as e:
            raise NexusError(f"写不了体检结果（{e}），没有开始。") from None
        auto.running = {"task": "体检", "agent": "nexus", "role": ROLE, "round": 1, "since": data["at"]}
        auto.checker = threading.Thread(target=_work, args=(auto, data, auto.running, auto.calls.gen), name="nexus-check", daemon=True)
        auto.checker.start()
    return auto.status()


def _work(auto, data: dict, job: dict, gen: int) -> None:
    try:
        _measure(auto, data, gen)
    except Exception as e:  # 兜底：照样清理、写结果、让出运行位
        log.exception("体检出错")
        data.update(state="error", reason=f"体检没有做完：{e}")
    if job.get("stopped") or gen != auto.calls.gen:  # 被结束的进程退出码也是 1，不能当成测试失败
        data.update({k: BLANK[k] for k in ("code", "passed", "failed", "names", "ignored", "leftover")}, state=STOPPED, reason=HALTED)
        data.pop("runs", None)
    if data["commit"]:
        data["cleanup"] = _clean(auto)
    with auto.cond:
        try:
            if auto.lockfile is not None:
                shared._write(auto.dir / FILE, data)
        except OSError:  # 文件里还是「进行中、待清理」：看板会显示成中途关闭，可以重试清理
            log.exception("体检结果写入失败")
        auto.running = None
        auto.cond.notify_all()


def _measure(auto, data: dict, gen: int) -> None:
    from nexus import worktree  # worktree 经 commit 用到 scheduler，不能在模块开头导入
    from nexus.auto.scheduler import load_settings
    try:
        made = worktree.create_check(auto.git)
    except NexusError as e:  # 建到一半的由 worktree 清掉；原来就在那里的不自动删
        return data.update(state="error", reason=f"没有建成体检目录：{e}", cleanup=_left(auto, str(e)))
    path, data["commit"] = Path(made["worktree"]), made["commit"]
    if not (tests := load_settings(flow.Rules(auto.git, made["commit"])).tests):
        raise NexusError(NO_TESTS)
    left = lambda: _list(lambda: [x for x in worktree.Repo(path, auto.git.main).unsaved() if not x.startswith("子模块 ")])  # noqa: E731
    r, out = checks.measure(auto, tests, auto.dir / LOG, gen, path, lambda: "、".join(left()[:8]))
    data.update(r, log=LOG, names=_list(lambda: checks.failures(out)))  # 用了沙箱的另有 runs：沙箱里外分开的命令和数量
    if gen == auto.calls.gen:  # 被立即停止时不再检查，直接清理
        data["leftover"] = left()
        if data["state"] != "pass":  # 主目录最上层被忽略的内容：只列名称，不读内容
            data["ignored"] = _list(lambda: sorted(p for p in auto.git._text(*IGNORED).split("\0") if p and "/" not in p[:-1]))


def _list(find) -> list[str]:
    try:
        items = find()
    except NexusError as e:
        return [f"（没有查成：{e}）"]
    return items if len(items) <= LIST_MAX else [*items[:LIST_MAX], f"……共 {len(items)} 项，只列出前 {LIST_MAX} 项"]


def _clean(auto) -> dict | None:
    """清理体检目录。清掉了返回 None，否则返回位置和原因。"""
    from nexus import worktree
    for i in range(TRIES):
        time.sleep(PAUSE if i else 0)
        try:
            if (why := worktree.clean_check(auto.git)["reason"]) is None:
                return None
        except Exception as e:  # 不该清理时是 NexusError；别的意外也不能让运行位一直占着
            why = str(e)
    return _left(auto, why)


def clean(auto) -> dict:
    """「重试清理」：当场做完再返回。没有要清理的就什么也不做。"""
    _owned(auto)
    if not _cleaning.acquire(blocking=False):
        raise NexusError("正在清理体检目录，请稍等。")
    try:
        with auto.cond:
            if _live(auto):
                raise NexusError("体检正在运行，结束后会自己清理；要停下它请点「立即停止」。")
            pending = _load(auto).get("cleanup")
        if pending:  # 这期间不会有新的体检：cleanup 还在，start 会拒绝
            left = _clean(auto)
            with auto.cond:
                _owned(auto)
                data = {**_load(auto), "cleanup": left}
                shared._write(auto.dir / FILE, data if data["state"] != RUNNING else {**data, "state": STOPPED, "reason": CRASHED})
    except OSError as e:
        raise NexusError(f"写不了体检结果（{e}），请稍后重试。") from None
    finally:
        _cleaning.release()
    return view(auto)
