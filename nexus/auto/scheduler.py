"""自动流转：勾选的任务首次实现、review 评审、fail 后返工，approve 等人工确认。
调度器按任务库状态决定下一步，CLI 通过受保护的 MCP 配置绑定身份。配置了 [tests] 时，评审通过后运行全量测试（checks.py）。
命令校验和启动复用群聊入口，评审只读，Claude / Codex 实现时可写。
每次调用前后检查 BASE 和配置追加的受保护路径，期间 HEAD 不能改变（唯一豁免是 EXEMPT；调起之前就有的本机 Claude 设置见 changes）。
有任务目录的任务（T-105）在它的目录里做，检查的也是那里；主目录在运行期间的变化只记录，不停下（checks.watched）。启用后自动开工的新任务先建目录再调起（T-108）。
开关和立即停止通过代次作废在途决定。计数、日志和独占锁在数据目录 auto-runs/<项目>/ 下。
额度用完的识别、自动释放和等待见 quota.py。"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from nexus import auto_config, calls, claims, db, doctor, exe, flow, reply, spend, worktree
from nexus.auto import checks, globals as shared, health, quota, restart, starter, usage
from nexus.auto_config import Plan, _int, _tests
from nexus.chat import agents, config as chat
from nexus.config import AGENTS, project_slug
from nexus.db import NexusError
from nexus.gitops import Git
from nexus.tools import attach, sandbox_test

if os.name == "nt":
    import msvcrt
else:
    import fcntl

log = logging.getLogger("nexus.auto")
BASE = (".mcp.json", ".codex/", ".claude/", ".agents/", ".nexus/chat.toml", ".nexus/auto.toml", ".nexus/auto/", ".nexus/notify.toml",
        ".nexus/flow.toml", ".nexus/CONFIRMED.md", "AGENTS.md", "CLAUDE.md", "AGENTS.override.md", "CLAUDE.local.md", "GEMINI.md",
        ".gemini/")  # 写死、不可移除的受保护路径（都从项目根目录算起）：auto.toml 的 protected 只能在此基础上追加
EXEMPT = ".claude/scheduled_tasks.lock"  # 写死的唯一豁免：Claude Code 运行时生成的锁文件，不是配置、不影响权限；只认这一个完整路径，配置改不了
LOCAL, SOURCES = attach.LOCAL, ("--setting-sources", "user,project")  # 本机的 Claude Code 设置文件；自动调起的 Claude 带 SOURCES，不读它（T-154）
REL = re.compile(r"(?!(.*/)?\.\.?(/|$))[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*/?")  # 项目内的相对路径：没有 . 和 .. 段，没有 git 的通配和魔法前缀
ROLES = {"review": "评审", "implement": "返工"}  # auto.toml 里命令和模板的角色
LABEL = {**ROLES, starter.ROLE: "第一次实现"}  # 第一次实现（T-021）用 implement 的命令、first.md 的模板
KIND = {"review": "review", "implement": "implement", starter.ROLE: "implement"}  # 调用用 auto.toml 里哪个角色的命令
COUNT = {"implement": "rework", starter.ROLE: "first"}  # 实现类调用：_tasks() 里连续交还次数的字段
EXPECT = {"review": ("approve", "todo"), "implement": ("review",), starter.ROLE: ("review",)}  # 调用结束后任务应该处于的状态
TASK_DIR, LOG_NAME = re.compile(r"T-\d{3,9}"), re.compile(r"\d{1,4}-(claude|codex|agy|tests)\.log")
MCP = "--mcp-config=.mcp.json"  # Claude 带 --strict-mcp-config：只加载项目根目录受保护的 .mcp.json（nexus 服务和它的 NEXUS_AGENT）
GIT = ("-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false")  # 结果只来自 git 自己比较，不用 fsmonitor 和未跟踪缓存
OTHER = "另一个看板实例正在负责自动流转"
HANDOFFS = "连续交还两次，需要人工处理"  # 暂停原因的开头，后面接交还的原因和怎么继续（T-155，见 _job）
LIMIT = "已达自动轮数上限"
SYNCED = """- 这次是把目标分支的新提交合进任务分支以后的重新评审：之前的评审结论已经作废，请重新看本任务的全部改动，重点看它和目标分支现在的代码合在一起还对不对。
  交接包和 claim_task 给出的改动只有本任务的；目标分支带来的改动不在里面，也不用评审。
"""  # 接在 PLACE 后面（T-112）
PLACE = """

以下由 Nexus 按这个任务的实际情况补充，和上文不一致时以这里为准：
- 工作目录：{dir}（分支 {branch}）。这个任务在自己的目录里做，上文说的「项目目录」「项目根目录」都指它，你已经在这里启动。
- 只在工作目录里读写文件和运行命令（评审时仍然只读）。主目录 {main} 里的同名文件不是这个任务的，不要读写。
- 工作目录里没有 .venv。运行测试时当前目录用工作目录，程序用主目录的绝对路径：{python}
- 这里的 git 命令可能被 CLI 的沙箱挡住（.git 在主目录里）。挡住时不要申请提权，改用 nexus 的 claim_task(task_id="{task}", path="改动清单里的路径", page=1) 看完整改动（只读）。
"""  # 接在提示词末尾（T-105、T-110）
PYTHON = ".venv/Scripts/python.exe" if os.name == "nt" else ".venv/bin/python"
PYTEST = ("Bash({posix} -m pytest:*)", "PowerShell({native} -m pytest:*)")  # Claude 在任务目录里做实现时追加的 --allowedTools，只有这两条（T-108）
HINT = "- 只有这两种写法不用批准（照抄，不加引号，后面接测试文件和参数）：Bash 里 {posix} -m pytest，PowerShell 里 {native} -m pytest\n"
PLAIN = re.compile(r"[\w./\\:-]+")  # 路径里有空格、括号等时，命令要加引号，和上面的规则对不上，还可能被拆成别的规则：不追加
EMPTY = {"day": "", "runs": 0, "rounds": {}, "paused": {}, "quota": {}}  # quota：任务因额度用完等待了几次（T-031）


def command_problem(agent: str, role: str, argv: tuple[str, ...]) -> str | None:
    """auto.toml 里的一条命令，用群聊的白名单校验（chat.config.readonly_problem，kind 就是角色）：评审与项目群相同，
    返工只多允许写文件。可以用返回 None，否则返回原因。"""
    if (agent, role) == ("agy", "implement"):
        return "Antigravity 只能当自动评审方（plan 模式），不能当自动实现方"
    return chat.readonly_problem(agent, argv, role) if argv else "不能是空命令"


@dataclass(frozen=True)
class Settings:
    max_rounds: int = 3  # 每个任务最多自动几轮（一轮 = 一次自动评审及它之前的一次返工；以交还结束的返工单独算一轮）
    daily_runs: int = 12  # 每天（本机日期）最多自动调用几次 CLI，评审和返工都算
    reviewer_order: tuple[str, ...] = ("codex", "claude", "agy")
    protected: tuple[str, ...] = BASE
    commands: dict = field(default_factory=dict)  # (agent, "review" / "implement") → 命令
    timeouts: dict = field(default_factory=dict)  # agent → 单次调用超时（秒）
    templates: dict = field(default_factory=dict)  # "review" / "implement"（/ "first"，可以没有）→ 提示词模板
    tests: Plan | None = None  # [tests]（T-068）；没有这一段时全量测试仍由人工运行
    source: str = ""  # 配置读自哪个提交（T-099，nexus/flow.py）；空串表示还没读到
    notes: tuple[str, ...] = ()  # 读取时工作区里没提交、没被采用的配置改动（看板显示）
    claude_auto_compact_window: int = auto_config.DEFAULT_WINDOW
    first_max_used_percent: int = 100


def _template(rules: flow.Rules, role: str) -> str:
    if (text := rules.text(rel := flow.TEMPLATE.format(role))) is None:
        raise NexusError(rules.absent(rel, f"提示词模板 {rel} 不存在（模板只由人维护，要提交）。"))
    if "{task}" not in text:
        raise NexusError(f"提示词模板 {rel} 缺少 {{task}}（模板只由人维护）。")
    return text


def load_settings(source: Path | flow.Rules) -> Settings:
    """从规则提交读 .nexus/auto.toml 和模板（都只由人维护、都受保护，见 nexus/flow.py）；有任何问题都抛 NexusError，开关不打开。
    source 是项目目录，或者已经定下提交的规则（和提醒配置一起读时用同一个提交）。"""
    try:
        rules, path = source if isinstance(source, flow.Rules) else flow.rules(Git(source)), flow.AUTO
    except flow.NoCommit:
        if os.path.lexists(source / flow.AUTO):
            raise
        raise NexusError(restart.UNCONFIGURED) from None  # 还没有提交、也没有配置的新项目：照旧算未配置
    if (data := rules.toml(path)) is None:
        raise NexusError(rules.absent(path, restart.UNCONFIGURED))
    auto, table, commands, timeouts = data.get("auto", {}), data.get("agents", {}), {}, {}
    auto = auto if isinstance(auto, dict) else {"reviewer_order": None}
    order, protected = auto.get("reviewer_order", list(Settings.reviewer_order)), auto.get("protected", [])
    if not (isinstance(order, list) and order and all(a in AGENTS for a in order) and len(set(order)) == len(order)):
        raise NexusError(f"{path} 的 [auto] 或 reviewer_order 无效：reviewer_order 只能是 claude / codex / agy，不能重复。")
    if not (isinstance(protected, list) and all(isinstance(p, str) and REL.fullmatch(p) for p in protected)):
        raise NexusError(f"{path} 的 protected 无效：只能是项目内的相对路径（字母、数字和 _ . - /，不能有 . 或 .. 这样的段）。")
    if old := {"test_command", "test_timeout_sec"} & set(auto):
        raise NexusError(f"{path} 里的 {'、'.join(sorted(old))} 已移除，请删掉：全量测试改用 [tests] 的 command 和 timeout_sec（评审通过后才运行）。")
    for name, a in table.items() if isinstance(table, dict) else [("?", None)]:
        if name not in AGENTS or not isinstance(a, dict) or set(a) - {"timeout_sec", *ROLES}:
            raise NexusError(f"{path} 的 [agents.{name}] 无效：agent 只能是 claude / codex / agy，只能写 timeout_sec、review、implement。")
        timeouts[name] = _int(a.get("timeout_sec", 1800), f"[agents.{name}] timeout_sec", 1, 6 * 3600)
        for role, cmd in ((r, a[r]) for r in ROLES if r in a):
            ok = isinstance(cmd, list) and all(isinstance(x, str) for x in cmd)
            if problem := command_problem(name, role, tuple(cmd)) if ok else "必须是字符串列表":
                raise NexusError(f"{path} 的 [agents.{name}] {role} 命令不能用：{problem}。")
            commands[(name, role)] = tuple(cmd)
    # 第一次实现的模板（T-021）可以没有：开关照常打开，只有要自动开工的任务暂停；有就要合格
    roles = [*ROLES, *([starter.ROLE] if rules.text(flow.TEMPLATE.format(starter.ROLE)) is not None else [])]
    return Settings(_int(auto.get("max_rounds", 3), "max_rounds", 1, 20), _int(auto.get("daily_runs", 12), "daily_runs", 1, 200),
                    tuple(order), tuple(dict.fromkeys([*BASE, *protected])), commands, timeouts,
                    {r: _template(rules, r) for r in roles}, _tests(data.get("tests"), path), rules.commit,
                    claude_auto_compact_window=auto_config.compact_window(auto),
                    first_max_used_percent=_int(auto.get("first_max_used_percent", Settings.first_max_used_percent), "first_max_used_percent", 0, 100),
                    notes=tuple(rules.notes()))


def _plain(git: Git, rel: str) -> bool:
    """rel（EXEMPT 或 LOCAL）在 HEAD、索引和工作区里都只是一个普通文件（或者不存在）时才豁免。git 用同一个路径报告 gitlink（子模块）
    里的改动、也可能是同名目录：这些情况一律不豁免，照常拦。git 出错由调用方按检查失败处理。"""
    if (git.project / rel).is_dir():
        return False
    staged = git._text(*GIT, "ls-files", "-s", "-z", "--", rel)  # 「<mode> <sha> <stage>\t<path>」
    tree = git._text(*GIT, "ls-tree", "-z", "HEAD", "--", rel)  # 「<mode> <type> <sha>\t<path>」
    return all(meta.split(" ")[0] in ("100644", "100755", "120000") and path == rel
               for e in (staged + "\0" + tree).split("\0") if e for meta, _, path in [e.partition("\t")])


def protected_changes(git: Git, protected) -> list[str]:
    """受保护路径相对 HEAD 的改动：已跟踪文件的修改、删除和暂存，未跟踪和被忽略的文件，以及索引上让 git 不再比较工作区的
    assume-unchanged / skip-worktree 标记（写成「路径（索引标记 X）」）。任务目录要和同步点比，所以另加从那里到 HEAD 之间提交过的（写成
    「路径（已提交）」）。路径不区分大小写：Windows 上 .Claude/ 就是 .claude/；豁免仍只认 EXEMPT 原样的完整路径。
    只读 git、没有副作用；git 出错抛 NexusError。"""
    specs = [f":(icase){p}" for p in protected]
    out = git._text(*GIT, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored", "--no-renames", "--", *specs)
    flags = git._text(*GIT, "ls-files", "-v", "-z", "--", *specs)
    skip, done = EXEMPT if _plain(git, EXEMPT) else None, ""
    if sync := getattr(git, "sync", None):  # --ignore-submodules=none：任务分支里的 .gitmodules 不能让 git 跳过子模块
        done = git._text(*GIT, "diff", "--name-only", "-z", "--no-renames", "--ignore-submodules=none", sync, "HEAD", "--", *specs)
    return [f"{p}（已提交）" for p in done.split("\0") if p and p != skip] + [e[3:] for e in out.split("\0") if e and e[3:] != skip] + [
        f"{e[2:]}（索引标记 {e[0]}）" for e in flags.split("\0") if e[:1] not in ("", "H") and e[2:] != skip]


def local_state(git: Git) -> tuple:
    """LOCAL 现在的样子：内容（没有这个文件是 None，是链接就读链接本身）和它在 git 里的状态。读不了时和什么都不相等，按变了处理。"""
    path = git.project / LOCAL
    try:
        raw = os.readlink(path) if path.is_symlink() else path.read_bytes() if os.path.lexists(path) else None
        out = git._text(*GIT, "status", "--porcelain=v1", "--untracked-files=all", "--ignored", "--", LOCAL)
        return raw, out.replace("!!", "??")  # 运行期间只是改了 .gitignore，不算这个文件变了
    except (NexusError, OSError):
        return object(), ""


def changes(git: Git, protected, before: tuple | None = None) -> list[str]:
    """会让自动流转停下的改动（_guard、checks 和安全页共用）：protected_changes 里去掉已经存在的 LOCAL（T-154），只认这一个完整路径上的
    普通文件，而且本机的 Claude 要支持 SOURCES。before 是调起前一刻的 local_state：运行期间它变了就算，不管支不支持。"""
    found = protected_changes(git, protected)
    if before is not None and (now := local_state(git)) != before:
        how = "新建" if before[0] is None else "删除" if now[0] is None else "修改"
        return [f"{LOCAL}（运行期间被{how}）", *(p for p in found if p != LOCAL)]
    if LOCAL in found and (path := git.project / LOCAL).is_file() and not path.is_symlink() and _plain(git, LOCAL) and doctor.skips_local(git.project):
        found.remove(LOCAL)
    return found


def _lock(path: Path):
    """系统级独占文件锁（Windows：msvcrt.locking；其他系统：flock）。锁住返回打开的文件（关闭它或进程退出时由系统释放），拿不到返回 None。"""
    f = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        f = open(path, "a+b")
        if os.name == "nt":  # 锁文件末尾之外的一个字节：Windows 的字节锁是强制的，这样别人读这个（空）文件不受影响
            f.seek(1 << 30)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f
    except OSError:
        if f:
            f.close()
        return None


class Auto:
    """构造时关闭，只有看板启动入口会自动开启。同一时间只运行一个调用，后台每 interval 秒检查一次。"""

    def __init__(self, project: Path, dbp: Path, data_root: Path, interval: float | None = 10):
        self.project, self.db = Path(project).resolve(), Path(dbp)
        self.git = Git(self.project)
        key = hashlib.sha1(str(self.project).casefold().encode()).hexdigest()[:8]  # 与群聊附件同一套项目目录名
        self.dir = Path(data_root).resolve() / "auto-runs" / f"{project_slug(self.project)[:40]}-{key}"
        self.cond = threading.Condition()
        self.calls = agents.Calls(self.cond)  # 调用代次（与群聊共用）：立即停止加一并结束进程树，旧代次不再启动
        self.switch = 0  # 开关代次：开启、关闭、立即停止、整体停下都加一；在途的开启请求和调度决定只在它没变时生效
        self.enabled, self.running, self.halt, self.state = False, None, "", None  # halt：整体停下的原因；state 为 None 时不调起
        self.starting = None  # 选好了、正要调起的任务号，一直留到调用结束（见 hold）
        self.settings = Settings()  # 真正生效的配置在打开开关时读；这里只为显示上限
        with contextlib.suppress(NexusError):
            self.settings = load_settings(self.project)
        self.root = Path(data_root).resolve()  # H3：全局协调文件所在的数据目录
        self.waits, self.queued = {}, {}  # 因 agent 忙在等待的任务：看板显示的，和这次检查里 quota.choose 写下的
        self.poller = None  # 只有看板入口取得项目锁后才允许主动查询
        shared.register(self.db, self.root, self.project.name)  # 让 db 的限流读写也走全局限流
        checks.DIRS[shared._key(self.db)] = self.dir  # 提交时按任务库找全量测试的结果
        self.boot_claim = self.checker = None  # boot_claim：只为启动时已中断的领取发重启提醒；checker：体检的后台线程（health.py）
        self.lockfile = _lock(self.dir / "auto.lock")  # 同一项目只有一个看板实例负责自动流转（跨进程、跨端口）
        if self.lockfile is None:
            self.halt = f"{OTHER}（拿不到 {self.dir / 'auto.lock'} 的独占锁）：这个看板不启动调度器，也不能打开开关。"
            return
        restart.detect(self)  # 在读计数文件之前保存上次非正常退出的标记，等开启结果再决定是否提醒
        with self.cond:
            self._refresh()
        if interval:
            threading.Thread(target=self._loop, args=(interval,), name="nexus-auto", daemon=True).start()

    def enable(self, on: bool, rules: flow.Rules | None = None) -> dict:
        """锁外重读配置（给了 rules 就从它的提交读），锁内核对代次并重读计数。开关变化作废更早的请求和调度决定，不结束正在运行的调用。"""
        with self.cond:
            switch = self.switch
        if on and self.lockfile is None:
            raise NexusError(f"{OTHER}：这个看板不能打开开关。")
        settings = load_settings(rules or self.project) if on else None
        with self.cond:
            if on and switch != self.switch:
                raise NexusError("这次开启请求发出之后有过关闭、立即停止或整体停下，已作废；确实要开启请重新点「开启」。")
            if on and not self._refresh():
                raise NexusError(self.halt)
            if on and self.running:
                raise NexusError("有自动调用正在运行：等它结束，或先点「立即停止」，再打开开关。")
            self.switch += 1
            if on:
                self.settings, self.halt = settings, ""
            self.enabled = on
            restart.mark(self, on)  # T-032：开关开着时数据目录里有运行标记
            self.cond.notify_all()
        return self.status()

    def stop(self) -> dict:
        """立即停止：关掉开关（开关代次加一），调用代次加一并结束正在运行的 CLI 的整个进程树；之后不会再有新调用，直到人重新打开开关。"""
        with self.cond:
            if self.lockfile is None:  # 不负责自动流转的实例什么也没运行
                return self._status()
            busy, problem = self.running, self.calls.cancel()
            if busy:
                busy["stopped"] = True  # 人停的，不算调用失败：不暂停任务
            role = busy and busy.get("role")
            self._off("已立即停止" + (f"：结束了 {busy['task']} 的全量测试，这次不算结果" if role == checks.ROLE else
                                      "：结束了体检，没有结果，正在清理体检目录" if role == health.ROLE else
                                      f"：结束了 {busy['agent']} 对 {busy['task']} 的调用（任务如果停在 doing / reviewing，"
                                      "请在看板上释放）" if busy else "") + (f"；但清理进程树失败：{problem}" if problem else "") + "。")
        return self.status()

    def close(self) -> None:
        """看板退出：立即停止，并释放文件锁（进程退出时系统也会释放）。"""
        if self.poller:
            self.poller.close()
        self.stop()
        if self.checker:
            self.checker.join(health.CLOSE_SEC)  # 等体检清理完；等不到的下次启动后显示「待清理」
        with self.cond:
            f, self.lockfile = self.lockfile, None
        if f:
            f.close()

    def resume(self, task_id) -> dict:
        """解除暂停，自动轮数清零。因连续交还两次暂停的，从这时起重新数（T-155）。"""
        tid = db.fmt_id(db.parse_id(task_id))
        with self.cond:  # 先重读计数文件（读不了照常整体停下），检查和清除在同一次持锁里：调度器不会在两者之间写入暂停
            if self.lockfile is None or not self._refresh():
                raise NexusError(self.halt)
            if tid in self.state["paused"] and any(db.fmt_id(t["id"]) == tid and max(t["rework"] or 0, t["first"] or 0) >= 2 for t in self._tasks()):
                db.recount(self.db, tid)  # 先记下再解除：解除时出错的话任务还是暂停，再点一次就行
            if not self._update(lambda st: [st[k].pop(tid, None) for k in ("paused", "rounds", "quota")]):
                raise NexusError(self.halt)
            self.cond.notify_all()
        return self.status()

    def status(self) -> dict:
        done = self._done()  # 锁外只读任务库：看板把已完成任务的记录折叠起来
        with self.cond:
            return self._status(done)

    @staticmethod
    def review_edit(t, reason, running):
        # 兼容已持久化的暂停原因，只开放评审选人和调用失败，不绕过轮数上限等暂停。
        if t["status"] == "review" and (
                reason.startswith(("指定评审者 ", "没有可用的评审方"))
                or re.match(r"(?:调用出错，已暂停：)?(?:claude|codex|agy) 评审结束后 ", reason)):
            return None if running else "retry"
        if not t["reviewed"] and not (running and running["task"] == db.fmt_id(t["id"]) and running["role"] == "review"):
            return "assign"
        return None

    def board_status(self) -> dict:
        """GET 只读快照。复用调度器的资格、标记和额度判断，慢查询放在锁外。"""
        state = self.status()
        state["usage"], state["check"] = usage.snapshot(self.root), health.view(self)
        state["api"] = {a: spend.state(self.root, a) for a in ("claude", "codex")}  # 用会员登录还是哪个 API 接入，今天花了多少（T-142）
        state["same_model"] = calls.same(*(use.get("model") for use in state["api"].values()))  # 两家的接入填了同一个模型（T-143）
        try:
            for a, use in state["api"].items():  # 用 API 的只显示人设的限流
                use |= {"until": quota.limited(self, a, True)} if use["api"] else {}
            tasks = self._tasks()
            state["interrupted"] = restart.interrupted(self, state)
            with contextlib.suppress(NexusError):  # 记录读不了时没有这一项，页面不写是哪一种
                run = restart.read(self)  # 现在由自动调起的会话持有的任务（T-137）：最近一次调用自己的领取，还没有离开过
                state["auto_held"] = run["task"] if run and restart.held(self, run["task"], run["role"], run["agent"]) else None
            with contextlib.suppress(NexusError):  # auto.toml 有问题时不显示，原因在打开开关时报告
                state["tests"] = checks.board(self, tasks)
            state["dirs"] = self._dirs(tasks)
            with self.cond:
                marks = starter.read(self)
                settings = self.settings if self.enabled else None
            idle = settings and not any(t["status"] in db.IN_FLIGHT for t in tasks)
            starts = {db.fmt_id(t["id"]): starter.agent(t, marks) for t in tasks
                      if t["status"] == "todo" and t["first"] is not None}
            state["starts"] = starts
            state["first_wait"] = {
                a: wait for a in set(starts.values()) if settings and a and not state["api"][a]["api"]
                and (wait := usage.wait_first(self.root, a, settings.first_max_used_percent, state["usage"][a]))}
            # 要自动接着做的任务 → 能做它的几家；其中现在被限流的（T-144）。只给页面写明在等什么，不影响调度
            state["candidates"] = {db.fmt_id(t["id"]): [n for n in self._names(t, role, marks, self.settings) if (n, KIND[role]) in self.settings.commands]
                                   for t in tasks if (role := self._role(t, marks))}
            state["limited"] = {a: {"until": until, "auto": not api and quota._recognized(self.db, a, until), "origin": shared.origin(self.root, a, until)}
                                for a in sorted(set().union(*state["candidates"].values())) for api in [state["api"].get(a, {}).get("api", False)]
                                if (until := quota.limited(self, a, api))}
            state["assignments"] = {
                db.fmt_id(t["id"]): {"implementer": m.get("agent"), "reviewer": m.get("reviewer", "auto"),
                                     "can_implement": t["first"] is not None and not t["implementers"],
                                     "can_review": bool(self.review_edit(
                                         t, state["tasks"].get(db.fmt_id(t["id"]), {}).get("paused", ""), state["running"])),
                                     "auto_start": bool(m) and m.get("auto_start", True)}
                for t in tasks if t["status"] != "done" for m in [starter.bound(t, marks)]}
            if starts and not state["halt"]:
                s = settings or load_settings(self.project)
                if starter.ROLE not in s.templates:
                    raise NexusError("缺少 .nexus/auto/first.md")
                chosen = set(starts.values()) - {None}
                state["missing_commands"] = [a for a in chosen if (a, "implement") not in s.commands]
            if idle and any(starts.get(db.fmt_id(t["id"])) and not self._needs_dir(t) or t["status"] == "todo" and t["rework"] is not None for t in tasks):
                state["dirty"] = self.git.dirty()
        except (NexusError, sqlite3.Error, OSError, ValueError) as e:
            state["start_error"] = str(e)
        return state

    def _dirs(self, tasks: list[dict]) -> dict:
        """看板用（只读）：没完成、有任务目录的任务 → 目录、分支、为什么还不能自动开始（wait），以及运行期间主目录有过哪些变化（main）。"""
        out = {}
        for t in tasks:
            if t["status"] == "done" or not (row := worktree.record(self.db, t["id"])):
                continue
            wait, main = "", shared._read(self.dir / (tid := db.fmt_id(t["id"])) / checks.MAIN)
            if t["status"] == "todo" and not t["has_wip"]:
                try:
                    wait = "任务目录里有不属于这个任务的未提交改动，处理后才能自动开始" if self._at(t).dirty() else ""
                except NexusError as e:
                    wait = str(e)
            out[tid] = {"path": row["worktree"], "branch": row["branch"], "wait": wait, "main": main if isinstance(main, list) else []}
        return out

    def _done(self) -> set[str]:
        """只读：任务库里状态为 done（人工确认完成，之后不会再变）的任务号；读不了任务库就当作没有（不折叠，也不能清理）。"""
        with contextlib.suppress(sqlite3.Error), db._read(self.db) as conn:
            return {db.fmt_id(r[0]) for r in conn.execute("SELECT id FROM tasks WHERE status = 'done'")}
        return set()

    def clean(self, tasks) -> dict:
        """清理确认框里列出的已完成任务的日志（SPEC 第 14 节 T-019）：任务号按格式校验，且必须是任务库里现在为 done 的，有一个不是就整个
        拒绝。日志目录 = auto-runs/<项目>/<任务号>，解析后仍在 auto-runs 里、是真实目录（不是链接或目录联接）才删。今日调用次数不动。"""
        tids = sorted(set(tasks)) if isinstance(tasks, list) and all(isinstance(t, str) for t in tasks) else []
        if not tids or not all(TASK_DIR.fullmatch(t) for t in tids) or not set(tids) <= self._done():
            raise NexusError("只能清理状态为「已完成」的任务的日志：列表为空，或有任务号不存在、不是已完成。什么都没删，请刷新后重试。")
        dirs = [self.dir / t for t in tids]  # self.dir 由启动时 resolve 过的数据目录拼成，self.dir.parent 就是 auto-runs 根目录
        with self.cond:
            if self.lockfile is None:
                raise NexusError(f"{OTHER}：这个看板不能清理日志。")
            bad = [d.name for d in dirs if not d.resolve().is_relative_to(self.dir.parent)
                   or os.path.lexists(d) and (d.is_symlink() or d.is_junction() or not d.is_dir())]
            if bad:
                raise NexusError(f"{'、'.join(bad)} 的日志目录解析后不在 auto-runs 里、是链接或目录联接，或者不是目录："
                                 f"不跟随、不删除，什么都没改，请人工检查 {self.dir}。")
            if not self._update(lambda st: [st[k].pop(t, None) for k in ("rounds", "paused", "quota") for t in tids]):
                raise NexusError(self.halt)
            try:
                for d in dirs:
                    if d.is_dir():  # 没有日志目录就只清了计数
                        shutil.rmtree(d)
            except OSError as e:
                raise NexusError(f"清理没有完成（{e}）：轮数记录已清除，剩下的日志可以稍后再清理。") from None
        return self.status()

    def _status(self, done=()) -> dict:
        """（调用方持有 self.cond）看板显示用。没有副作用：只读内存和数据目录里的日志列表，不建目录。done：已完成的任务号。"""
        logs = {d.name: sorted((f.name for f in d.iterdir() if LOG_NAME.fullmatch(f.name)), key=lambda n: (int(n.split("-")[0]), n))
                for d in (self.dir.iterdir() if self.dir.is_dir() else ()) if TASK_DIR.fullmatch(d.name) and d.is_dir()}
        st, s = self.state or EMPTY, self.settings
        tasks = {t: {"rounds": st["rounds"].get(t, 0), "paused": st["paused"].get(t, ""), "logs": logs.get(t, []), "done": t in done}
                 for t in sorted({*st["rounds"], *st["paused"], *logs})}
        for t in logs:  # 每次调用用的是会员还是哪个接入、费用和模型（T-142 以前的日志没有）
            tasks[t] |= calls.shown(self.dir / t)
        return {"enabled": self.enabled, "owner": self.lockfile is not None, "halt": self.halt, "tasks": tasks,
                "running": self.running and {k: v for k, v in self.running.items() if k != "stopped"},
                "runs": self._runs(), "daily_runs": s.daily_runs, "max_rounds": s.max_rounds, "dir": str(self.dir),
                "rules": {"commit": s.source, "notes": list(s.notes)},  # 生效的配置来自哪个提交（T-099）
                "global": shared.summary(self.root, self.project.name, AGENTS), "waiting": self.waits}  # H3：全局计数、agent 在哪工作

    def read_log(self, task: str, name: str) -> str:
        path = self.dir / task / name  # 两段都按格式校验过（只有字母数字和 - .），拼不出数据目录以外的路径
        if not (TASK_DIR.fullmatch(task) and LOG_NAME.fullmatch(name) and path.is_file()):
            raise NexusError(f"日志 {task}/{name} 不存在。")
        return path.read_text(encoding="utf-8", errors="replace")

    def _load(self) -> dict:
        """读计数文件：不存在 = 还没运行过；读不了或内容异常抛 NexusError（暂停，不当作 0）。"""
        path = self.dir / "state.json"
        try:
            st = {"quota": {}} | json.loads(path.read_text(encoding="utf-8"))  # T-031 之前写的计数文件没有 quota
        except FileNotFoundError:
            return json.loads(json.dumps(EMPTY))
        except (OSError, ValueError, TypeError) as e:  # TypeError：内容不是 JSON 对象
            st = e
        if not (isinstance(st, dict) and set(st) == set(EMPTY) and isinstance(st["day"], str) and type(st["runs"]) is int
                and st["runs"] >= 0 and isinstance(st["rounds"], dict) and isinstance(st["paused"], dict) and isinstance(st["quota"], dict)
                and all(TASK_DIR.fullmatch(k) and type(v) is int and v >= 0 for k, v in [*st["rounds"].items(), *st["quota"].items()])
                and all(TASK_DIR.fullmatch(k) and isinstance(v, str) for k, v in st["paused"].items())):
            raise NexusError(f"计数文件 {path} 读不了或内容异常（{st if isinstance(st, Exception) else '格式不对'}）："
                             "自动流转已暂停，不会当作 0 重新计数。请检查它；确认要清零就删除这个文件，再打开开关。")
        return st

    def _refresh(self) -> bool:
        """（调用方持有 self.cond）重新读计数文件到 self.state；读不了或内容异常就不管开关开着没有都整体停下（state 置 None，不再调起），返回 False。"""
        try:
            restart.read(self)
            self.state = self._load()
        except NexusError as e:
            self.state = None
            self._off(str(e))
        return self.state is not None

    def _update(self, change) -> bool:
        """持有 self.cond 和项目锁时重读、修改并原子替换计数。读取失败整体停下，写失败抛 OSError。"""
        if self.lockfile is None or not self._refresh():
            return False
        change(self.state)
        tmp = self.dir / "state.json.tmp"
        tmp.write_text(json.dumps(self.state, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.dir / "state.json")
        return True

    def _runs(self) -> int:  # 今天已经调用了几次（换了一天就是 0）
        st = self.state or EMPTY
        return st["runs"] if st["day"] == date.today().isoformat() else 0

    def _pause(self, tid: str, reason: str) -> None:
        with self.cond:
            if self._update(lambda st: st["paused"].__setitem__(tid, reason)):
                self.switch += 1  # 选人失败时任务库和 running 都没变，也要让看板收到更新

    def _off(self, why: str) -> None:
        """（调用方持有 self.cond）整体停下：关开关、开关代次加一，写明原因。"""
        self.enabled, self.halt, self.switch = False, why, self.switch + 1
        restart.mark(self, False)
        self.cond.notify_all()

    def _at(self, t: dict) -> Git:
        """任务在哪个目录里做：没有任务目录的就是 self.git（主目录）。任务目录不见了、换了分支等抛 db.Moved。"""
        return worktree.git_for(self.db, self.git, t["id"])

    def _guard(self, s: Settings, head: str | None = None, t: dict | None = None, before: tuple | None = None) -> str | None:
        """受保护路径的改动（见 changes，before 也见那里）；给了 head 时 HEAD 也不能变（agent 不能提交）。都没有返回当前 HEAD；
        有任何一项（git 出错、任务目录不在任务分支上也算）就整体停下、在看板写明具体文件，返回 None。t：查这个任务所在的目录，默认主目录。"""
        at, row = self.git, worktree.record(self.db, t["id"]) if t else None
        try:
            at = self._at(t) if t else at
            now, changed = at.head(), changes(at, s.protected, before)
        except NexusError as e:
            now, changed = None, [f"（git 检查失败：{e}）"]
        if head and now != head and (now or not row):
            changed.insert(0, f"HEAD（运行期间从 {head[:12]} 变成了 {(now or '？')[:12]}；agent 不能提交）")
        if not changed:
            return now
        if row and (db.syncing(self.db, t["id"]) or worktree.record(self.db, t["id"]) != row):
            return None  # 检查期间人在同步规则（T-113）：看到的是合并带来的改动，不停下，下次再查
        what =f"{db.fmt_id(t['id'])} 的任务目录 {row['worktree']} 里受保护路径相对同步点 {row['sync_commit'][:12]} " if row else "受保护路径相对 HEAD "
        todo = attach.advice(at, changed, bool(row))
        with self.cond:
            self._off(f"检测到{' ' if row else ''}{what}有改动：{'、'.join(changed[:8])}" + (f" 等 {len(changed)} 项" if len(changed) > 8 else "")
                      + f"。自动流转已暂停，不再调起任何 CLI。{todo}处理完以后，点页面顶部的「自动流转」开关重新打开。")
        return None

    def _needs_dir(self, t: dict) -> bool:
        """启用了任务目录，而这个任务从没被领取过、还没有目录：调起之前要先建（T-108）。flow.toml 读不了时也算，建的时候会写明原因。"""
        try:
            return db.unstarted(t) and not worktree.record(self.db, t["id"]) and flow.current(self.git).worktree
        except NexusError:
            return True

    def _dirty(self, t: dict) -> bool:
        try:
            return self._at(t).dirty()
        except db.Moved:  # 不当作有改动跳过：选中它，调起前的检查会整体停下并写明原因
            return False
        except NexusError:  # 检查失败按有改动处理：不启动没有遗留改动的任务
            return True

    def _loop(self, interval: float) -> None:
        while True:
            with self.cond:
                self.cond.wait(interval)  # 打开开关、继续时立即醒来
            try:
                self.tick()
            except Exception as e:  # 兜底：意外只让自动流转整体停下，不让线程退出
                log.exception("自动流转出错")
                with self.cond:
                    self._off(f"自动流转出错，已关闭：{e}")

    def _tasks(self) -> list[dict]:
        """只读查询：所有任务，加上最近一次实现提交的 agent（submitter），以及连续交还了几次：rework 是返工中的，first 是还没做过
        第一次实现的（T-021）；不是就为 None。怎么数见 quota.HANDOFFS。back 是 AI 最近一次交还的原因，released 是人最近一次释放的事件序号。
        resync：等着做或正在做的是同步目标分支引起的重新评审，不计轮数（T-112）。"""
        latest = "SELECT task_id, {} FROM events WHERE id IN (SELECT MAX(id) FROM events WHERE {} GROUP BY task_id)"
        with db._read(self.db) as conn:
            tasks = [dict(r) for r in conn.execute("SELECT id, status, implementers, created_at, title, spec, has_wip, approve_manifest, released FROM tasks LEFT JOIN "
                                                    "(SELECT task_id, MAX(id) AS released FROM events WHERE action='handoff' AND actor='human' GROUP BY task_id) ON task_id = id ORDER BY id")]
            last = {r[0]: (r[1], r[2]) for r in conn.execute(latest.format("action, " + quota.HANDOFFS, "action NOT IN ('claim', 'reclaim', 'handoff', 'sync_rules', 'resume')"))}
            back = {r[0]: " ".join((r[1] or "").split()) for r in conn.execute(latest.format("detail", "action='handoff' AND actor<>'human'"))}
            reviewed = {r[0] for r in conn.execute("SELECT DISTINCT task_id FROM events WHERE to_status='reviewing'")}
            submitter = {r[0]: r[1] for r in conn.execute(latest.format("actor", "action='submit'"))}
            resync = {r[0] for r in conn.execute(latest.format("action", "action IN ('submit', 'resync')")) if r[1] == "resync"}
        # 最近一个领取、交还、同步规则、继续以外的事件：是评审 fail 或全量测试失败就是返工中，是创建就是还没做过第一次实现（进入评审、被阻塞就都不是了）；
        # 前置任务完成引起的解锁（unlock，H6b）且此前没有提交过也算还没做过，人工解除阻塞（unblock）不算
        n = lambda t, *actions: last[t["id"]][1] if last.get(t["id"], ("",))[0] in actions else None
        first = lambda t: n(t, "unlock") if t["id"] not in submitter and n(t, "unlock") is not None else n(t, "create")
        return [{**t, "rework": n(t, "review_fail", "test_fail"), "first": first(t), "submitter": submitter.get(t["id"]), "back": back.get(t["id"], ""),
                 "reviewed": t["id"] in reviewed, "resync": t["status"] in ("review", "reviewing") and t["id"] in resync} for t in tasks]

    def tick(self) -> str | None:
        """检查一次任务状态，需要时启动一个调用并等它结束。返回做了什么（给测试和日志看），什么都没做返回 None。"""
        with self.cond:
            checks.expire(self)
            self.queued = {}
            if not self.enabled or self.running or self.state is None or not self._refresh():  # 每次检查都重新读计数文件
                self.waits = {}
                return None
            s, switch = self.settings, self.switch
        tasks = self._tasks()
        busy = any(t["status"] in ("doing", "reviewing") for t in tasks)  # 有任务正在做（可能是人工开的会话）：不启动任何调用
        test = None if busy else checks.due(self, s.tests, tasks)
        job = None if busy or test or self._runs() >= s.daily_runs else self._job(tasks, s)
        with self.cond:
            if self.queued and self.queued != self.waits:
                self.switch += 1  # 开始排队时任务库和 running 都没变，也要让看板收到更新（这时没有选出 job）
            self.waits = self.queued
        if test:  # 不调用 CLI：不占每日次数，也不占轮数
            return checks.run(self, test, s, switch)
        if not job:
            return None
        with self.cond:  # 从这里到调用结束，hold 都不放行；正在同步规则的这次不调起，下次检查再看
            if db.syncing(self.db, job[0]["id"]):
                return None
            self.starting = db.fmt_id(job[0]["id"])
        try:
            return self._launch(*job, s, switch)
        finally:
            self.starting = None

    def hold(self, task_id, take) -> None:
        """「同步规则」占住任务（T-113，take 就是占住）：和上面决定调起用同一把锁，两边同时发生时只有一方成功。"""
        tid = db.fmt_id(db.parse_id(task_id))
        with self.cond:
            if tid in (self.starting, (self.running or {}).get("task")):
                raise NexusError(f"自动流转正要调起 {tid}，或者调用还没有退出：请等它结束，或先点「立即停止」，再同步规则。什么都没做。")
            take()

    @staticmethod
    def _role(t: dict, marks: dict) -> str | None:
        """这个任务接下来要自动做什么：评审、返工或第一次实现，都不是就为 None。"""
        if t["status"] != "todo":
            return "review" if t["status"] == "review" else None
        return "implement" if t["rework"] is not None else starter.ROLE if starter.agent(t, marks) else None

    @staticmethod
    def _names(t: dict, role: str, marks: dict, s: Settings) -> list[str]:
        """能做它的几家，按先后顺序；还没有看命令、额度和占用。"""
        if role != "review":
            return [starter.agent(t, marks) if role == starter.ROLE else t["submitter"]]
        order = s.reviewer_order if (reviewer := starter.bound(t, marks).get("reviewer", "auto")) == "auto" else [reviewer]
        return [n for n in order if n not in starter.DISABLED_REVIEWERS and n not in t["implementers"].split(",")]

    def _job(self, tasks: list[dict], s: Settings) -> tuple[dict, str, str] | None:
        """优先处理在途评审，否则按编号选首个未暂停的返工或自动开工任务，返回 (任务, 角色, agent)。
        任务所在的目录有未提交改动时，跳过自己没有遗留改动的任务（与 db.claim 一致，它们领取会被拒绝），让改动所属的返工先做完；
        有任务目录的只看自己的目录，要新建目录的从目标分支的提交建立，都不受主目录影响。"""
        with self.cond:
            if self.state is None or (marks := starter.load(self)) is None:  # 计数文件或自动开工记录异常，已整体停下
                return None
            paused, rounds = self.state["paused"].copy(), self.state["rounds"].copy()
        ready = [t for t in tasks if t["status"] == "todo" and self._role(t, marks) and db.fmt_id(t["id"]) not in paused]
        held = {}  # 目录（没有任务目录的都是 None）→ (有没有未提交改动, 查的时候是哪个任务)：每个目录只查一次

        def free(t: dict) -> bool:
            if db.syncing(self.db, t["id"]):  # 正在同步规则（T-113）：先做别的任务
                return False
            if self._role(t, marks) == starter.ROLE:
                agent = starter.agent(t, marks)
                if usage.wait_first(self.root, agent, s.first_max_used_percent) and not spend.state(self.root, agent)["api"]:
                    return False  # 只跳过这项，后面的返工和其他执行者仍可开工
            if t["has_wip"] or self._needs_dir(t):
                return True
            row = worktree.record(self.db, t["id"])
            if (key := row and row["task_id"]) not in held:
                held[key] = self._dirty(t), t
            return not held[key][0]

        if (t := next((t for t in tasks if t["status"] in db.IN_FLIGHT), None)) is None and ready:
            if (t := next(filter(free, ready), None)) is None:  # 都不能启动；改动在受保护路径里时照常整体停下、写明文件
                all(self._guard(s, None, x) for _, x in held.values())
        if t and t["resync"] and paused.get(db.fmt_id(t["id"]), "").startswith(LIMIT):
            del paused[db.fmt_id(t["id"])]  # 同步引起的重新评审不受轮数上限影响，之前因此暂停的也一样
        if t is None or t["status"] not in ("review", "todo") or (tid := db.fmt_id(t["id"])) in paused:
            return None  # 没有要做的，在等人工确认（approve），或者在途任务暂停了
        role = self._role(t, marks)
        if role != "review" and t[COUNT[role]] >= 2:
            return self._pause(tid, f"{HANDOFFS}。AI 最近一次交还的原因：{t['back'][:300]}{'……' * (len(t['back']) > 300)}。处理好以后，在任务页点「继续」，会重新计数、照常自动开工")
        if rounds.get(tid, 0) >= s.max_rounds and not t["resync"]:  # 返工、第一次实现也一样：做完了也没有评审轮数可用
            return self._pause(tid, f"{LIMIT}，等你决定（上限 {s.max_rounds} 轮）")
        if role not in s.templates:
            return self._pause(tid, starter.NO_TEMPLATE)
        if role == "review":
            reviewer = starter.bound(t, marks).get("reviewer", "auto")
            t["reviewer"] = None if reviewer == "auto" else reviewer
            if reviewer in starter.DISABLED_REVIEWERS:
                return self._pause(tid, "指定评审者 Antigravity 后台只读命令待修复，请更换评审者")
        agent, why = quota.choose(self, t, self._names(t, role, marks, s), s.commands, KIND[role], LABEL[role])
        return (t, role, agent) if agent else self._pause(tid, why) if why else None  # why 为空：等待额度或占用解除

    def _launch(self, t: dict, role: str, agent: str, s: Settings, switch: int) -> str | None:
        if self.poller and agent in self.poller.pending and not spend.state(self.root, agent)["api"]:
            return None  # 首次查询尚未完成，下一轮再检查该成员（用 API 的不看会员额度）
        tid = db.fmt_id(t["id"])
        info = {"project": self.project.name, "key": self.dir.name, "task": tid, "role": role, "since": db.now()}  # H3：写进 agent 锁旁边的 .json
        if self._needs_dir(t) and not (switch == self.switch and starter.prepare(self, t) and switch == self.switch):
            return None  # 没建成，或者期间点了关闭、立即停止：不调起，已经建好的目录留着下次用
        if (head := self._guard(s, None, t)) is None:
            return None
        if role != "review" and not t["has_wip"] and self._dirty(t):
            return None  # 选好之后工作区才有改动：等干净再调起，不消耗额度
        at = self._at(t)
        try:  # 写了 sandbox = true 的项目（T-123）：Claude 做实现时只能在沙箱里跑测试，deny 是要禁用的规则
            boxed = agent == "claude" and role != "review" and checks.boxed(self, t)
            deny = sandbox_test.pytest_rules(at.project, self.project) if boxed else None
        except NexusError as e:
            return self._pause(tid, f"没有调起 Claude：{e}")
        if (hold := shared.try_hold(self.root, agent, info)) is None:
            return None  # 选好之后刚被别的项目占用：下一次检查再排队
        with hold, contextlib.ExitStack() as cleanup:  # H3：agent 锁在 CLI 结束后（包括出错、不启动）释放
            try:
                call = cleanup.enter_context(spend.start(self.root, agent, KIND[role], s.timeouts.get(agent, 1800), self.project if at is self.git else at.project,
                                                         self.project, exe.INSTALL, f"{tid} {LABEL[role]}"))
            except spend.Full:
                return None  # 别的项目刚用完今天的额度：和额度用完一样等待，不占轮数和次数
            except NexusError as e:
                return self._pause(tid, f"没有调起 {agent}：{e}")
            if role == starter.ROLE and not call.row and usage.wait_first(self.root, agent, s.first_max_used_percent):
                return None  # 选人到取得锁之间，额度或接入可能发生变化
            if quota.limited(self, agent, bool(call.row)):  # 选人期间可能刚查到额度用完
                return None
            with self.cond:  # 选好之后被停止或动过开关、到了全局每日上限（H3，项目自己的上限在 tick 里查）：不启动
                if switch != self.switch or not self.enabled or self.running or not self._refresh():
                    return None
                gen = self.calls.gen
                def count(st: dict) -> None:  # 在 _update 里改刚从文件读到的计数（self.state 就是 st）
                    st["rounds"][tid] = st["rounds"].get(tid, 0) + (role == "review" and not t["resync"])
                    if t["resync"]:
                        st["paused"].pop(tid, None)  # 能走到这里的只有轮数上限的暂停（见 _job）
                    st.update(day=date.today().isoformat(), runs=self._runs() + 1)
                if not (run := restart.record(self, t, role, agent)):
                    return None
                try:
                    if shared.take(self.root, self.project.name) or not self._update(count):
                        return None
                    self.running, no = run, run["round"]
                    run.update({"resync": True} if t["resync"] else {})  # 没算轮数，额度用完时也不退（quota.handle）
                finally:
                    if not self.running:
                        restart.clear(self)
            try:
                values = {"task": tid, "round": no, "max_rounds": s.max_rounds, "project": self.project.name}
                prompt = re.sub(r"\{(task|round|max_rounds|project)\}", lambda m: str(values[m[1]]), s.templates[role])
                own = {} if at is self.git else {"cwd": at.project}
                if own:
                    python, place = (exe.INSTALL if boxed else self.project) / PYTHON, re.sub(r"(?m)^.*\{python\}\n", "", PLACE) if boxed else PLACE
                    prompt = prompt.rstrip("\n") + place.format(dir=at.project, branch=at.branch, main=self.project, python=python, task=tid)
                    if agent == "claude" and role != "review" and PLAIN.fullmatch(str(python)):
                        *own["allow"], hint = [x.format(posix=python.as_posix(), native=python) for x in (checks.BOXED if boxed else (*PYTEST, HINT))]
                        prompt += hint
                    prompt += SYNCED * t["resync"]
                if boxed:  # 群聊和其他 CLI 都不带 NEXUS_DATA_DIR；跑测试的命令要用它
                    prompt += "" if "allow" in own else checks.NO_TESTS
                    own |= {"deny": deny, "env": {"NEXUS_DATA_DIR": str(self.root)}}
                own |= {"call": call} if call.row else {}
                before = local_state(at)
                with checks.watched(self, at, run, s.protected):
                    problem, out = self._invoke(agent, role, s, prompt + reply.tail(self.db), self.dir / tid / f"{no}-{agent}.log", gen, **own)
                if agent == "claude" and not call.row:
                    usage.claude(self.root, out, problem, "--verbose" in s.commands[agent, KIND[role]], info["since"])
                with self.cond:  # 额度处理可能自动释放任务，记录损坏时也要拦住
                    check_quota = problem and self.lockfile and self._refresh()
                until = quota.after(self, tid, role, agent, problem, out, bool(call.row)) if check_quota else None
                after = next((x for x in self._tasks() if x["id"] == t["id"]), {"status": "（已删除）", "rework": None, "first": None})
                k = COUNT.get(role)  # 返工、第一次实现：调用前后连续交还的次数多了，或者期间人点了释放（额度用完时自动释放的不算），就是以交还结束
                status, handed = after["status"], bool(k) and after["status"] == "todo" and ((after[k] or 0) > t[k] or not until and after["released"] != t["released"])
                with self.cond:
                    stopped = self.running.get("stopped")
                    if handed:  # 返工、第一次实现以交还结束：也算一轮（今日调用次数在调起时已经加过）
                        self._update(lambda st: st["rounds"].__setitem__(tid, st["rounds"].get(tid, 0) + 1))
                if self._guard(s, head, t, before) and not (stopped or until or handed) and status not in (*EXPECT[role], "doing", "reviewing"):
                    hint = "请更换评审者或恢复后继续" if t.get("reviewer") else "等你处理"
                    self._pause(tid, f"{quota.ERROR + '：' if problem else ''}{agent} {LABEL[role]}结束后 {tid} 的状态没有按预期变化（现在是 "
                                     f"{status}）：{problem or '没有报错'}。不自动重试，{hint}（日志 {no}-{agent}.log）")
            finally:
                with self.cond:
                    self.running = None
                    restart.finish(self)
        return f"{agent} {role} {tid}"

    def _invoke(self, agent: str, role: str, s: Settings, prompt: str, logfile: Path, gen: int, cwd: Path | None = None,
                allow=(), deny=(), env=None, call=spend.LOGIN) -> tuple[str | None, str]:
        """经群聊的入口在 cwd（任务目录，默认主目录）调起 CLI（agents.invoke：再校验一次命令、在 PATH 里解析、建进程树、超时结束），
        完整输出追加到日志；返回 (失败原因，正常结束为 None；stdout)。Claude 另由 Nexus 追加固定的 --mcp-config（受保护的 .mcp.json）和 SOURCES（本机版本支持时），有 allow、deny 时再加 --allowedTools、--disallowedTools。
        call：用会员登录还是 API 接入（T-142），用哪个和费用记在日志旁边。"""
        extra = ((MCP, *(SOURCES if doctor.skips_local(self.project) else ())) if agent == "claude" else ()) + (("--allowedTools", *allow) if allow else ()) + (("--disallowedTools", *deny) if deny else ())
        member = call.member(chat.Member(agent, agent, "", (agent,), "", s.commands[(agent, KIND[role])], agent, s.timeouts.get(agent, 1800),
                                         kind=KIND[role], extra=extra, compact_window=s.claude_auto_compact_window))
        trees, problem, model = [], None, calls.model_of(chat.launch_command(member))
        with self.cond:
            if self.running:  # 任务页在调用结束之前也写明模型（T-143）
                self.running["model"] = model
        result = None
        try:
            result = call.invoke(member, prompt, cwd or self.project, lambda make: trees.append(self.calls.start("auto", make, gen)) or trees[-1],
                                 (self.project,), **({"env": env} if env else {}))
        except (agents.CliError, OSError) as e:
            problem = claims.hide(str(e))  # 会写进暂停原因
        finally:
            with self.cond:
                self.calls.trees.pop("auto", None)
        out, err = getattr(trees[0], "output", (b"", b"")) if trees else (b"", b"")
        stdout = result.out if result and result.out else out.decode("utf-8", "replace")
        logfile.parent.mkdir(parents=True, exist_ok=True)
        with open(logfile, "a", encoding="utf-8") as f:  # 有的 CLI 会输出工具返回的内容，里面有领取码；日志在看板上能看，先去掉（T-137）
            f.write(claims.hide(
                f"===== {db.now()} {agent}{f'（{call.label}）' if call.row else ''}：{' '.join(chat.launch_command(member) + member.extra)}\n----- 提示词\n{prompt}\n----- stdout\n"
                f"{stdout}\n----- stderr\n{err.decode('utf-8', 'replace')}\n----- 结果：{problem or '正常退出'}\n\n"))
        calls.note(logfile, call.label, KIND[role], agent, *calls.summary(agent, model, stdout, result))
        return problem, stdout
