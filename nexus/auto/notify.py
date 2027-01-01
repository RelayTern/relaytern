"""需要人工处理时在 GitHub 开 issue 提醒（T-024，规则见 SPEC 第 15 节）。只在持有项目文件锁的看板实例里、用自己的后台线程调 gh api，
出错只记在看板上，不影响自动流转；被调起的 agent CLI 不带 GitHub 令牌（chat/agents.py 的 Tree）。
- 仓库：每次尝试开启时读一次已提交的 .nexus/notify.toml，和 auto.toml 用同一个提交（nexus/flow.py）。成功后只用缓存，agent 运行期间改写提交也不生效。
  非正常退出后开启失败只用本次读取结果发重启提醒。开 issue 前确认私有。gh 的参数只有固定的方法、
  接口路径（只含校验过的仓库名和 issue 号）和 --input -，标题、正文以 JSON 经 stdin 传；在数据目录里运行。
- 事件按现在的状态算，只读任务库和计数文件；正文只有项目名、任务号、人写的任务标题、事件、时间和 PAUSES / HALTS 里的固定原因文案。
  T-031：Nexus 识别到额度用完的成员一条「<成员> 额度用完，预计 HH:MM 恢复」（恢复后关闭）；认不出的调用出错是「调用出错，已暂停」，
  这两种的正文都没有任务标题，只有 Nexus 生成的字段和固定文案。
- 标题和正文在中文系统上用中文，其他用英文（T-152，nexus/lang.py）；任务标题和项目名原样。
- notify.json（{"repo": 仓库, "open": {事件: issue 号}}）每开、关一条就原子写入一次：同一事件不重复开，解除后关闭；换了仓库不碰旧的。"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import threading
from datetime import date, datetime

from fastapi import FastAPI

from nexus import db, flow, spend
from nexus.auto import checks, quota, restart, scheduler, starter
from nexus.chat import agents
from nexus.db import NexusError
from nexus.lang import say

log = logging.getLogger("nexus.notify")
CONFIG = flow.NOTIFY
REPO = re.compile(r"(?=[A-Za-z0-9-]{1,39}/)[A-Za-z0-9]+(-[A-Za-z0-9]+)*/(?!\.\.?$)[A-Za-z0-9._-]{1,100}")  # owner/name，GitHub 的规则
KEY = re.compile(r"(approve|paused|error|interrupted):T-\d{3,9}|daily:\d{4}-\d{2}-\d{2}|halt|restart|quota:(claude|codex|agy):\d{12}")  # notify.json 里的事件
INTERVAL, TIMEOUT = 30, 60  # 多久检查一次（开关、立即停止、继续这些操作会让它立即醒来）；一次 gh 调用最多多久（秒）
OTHER = "其他原因（详情见看板）"
QUOTA = "识别到额度用完：恢复前不调起它，到恢复时间自动继续，不需要人操作"  # 额度用完提醒的固定原因（T-031）
PAUSES = ((re.escape(quota.ERROR), "CLI 调用出错（报错、超时，或认不出的额度提示），详情见看板日志"),
          (re.escape(quota.TOO_MANY), "因额度用完等待超过 3 次"),
          (re.escape(scheduler.HANDOFFS), "连续交还两次，需要人工处理"), ("已达自动轮数上限", "已达自动轮数上限"),
          (re.escape(starter.NO_TEMPLATE), "没有第一次实现的提示词模板 .nexus/auto/first.md"),
          (re.escape(starter.NO_DIR), "没有建成任务目录，详情见看板"),  # T-108：原文里有路径和 git 的输出，不发
          ("没有可用的(评审|返工|第一次实现)方", "没有可用的评审方或实现方（没有配置命令、被标记限流或找不到命令）"),
          ("(claude|codex|agy) (评审|返工|第一次实现)结束后 ", "调用结束后任务状态没有按预期变化（超时、报错或额度用完）"),
          *((re.escape(text), f"{text}，详情见看板") for text in checks.PAUSES))  # T-068：只发固定的开头，不发测试输出
HALTS = (("检测到受保护路径相对 HEAD 有改动", "受保护路径相对 HEAD 有改动（具体文件见看板）"), ("计数文件 ", "计数文件读不了或内容异常"),
         (r"检测到 T-\d+ 的任务目录", "任务目录里有不允许的改动（具体见看板）"),
         ("自动开工记录 ", "自动开工记录读不了或内容异常"), ("自动流转出错", "自动流转出错"))


def fixed(reason: str, table) -> str:
    """把 Nexus 写的暂停 / 停下原因换成固定文案（按开头匹配）：原文本身不发，认不出的一律是 OTHER。"""
    return next((text for pattern, text in table if re.match(pattern, reason)), OTHER)


def read_config(rules: flow.Rules) -> str | None:
    """规则提交里的 .nexus/notify.toml 指定的仓库；没有这个文件就是没有配置，返回 None；格式不对抛 NexusError。"""
    if (data := rules.toml(CONFIG)) is None:
        if why := rules.absent(CONFIG, ""):
            raise NexusError(f"{why}；现在不发")
        return None
    repo = data["github"]["repo"] if set(data) == {"github"} and isinstance(
        data["github"], dict) and set(data["github"]) == {"repo"} else None
    if not (isinstance(repo, str) and REPO.fullmatch(repo)):
        raise NexusError(f'{CONFIG} 只能写 [github] 下的 repo = "owner/name"（GitHub 用户或组织名 / 仓库名）；现在的内容不合格，不发')
    return repo


class Notifier:
    """一个项目的 GitHub 提醒。sync() 检查一次；start() 起后台线程，每 interval 秒检查，auto.cond 被叫醒时也检查。建立时接管
    auto.enable：看板的 /api/auto/on、/off 在请求时才取 auto.enable，走的就是 Notifier.enable。"""

    def __init__(self, auto: scheduler.Auto, interval: float = INTERVAL):
        self.auto, self.interval, self.closed = auto, interval, False
        self.config: tuple[str | None, str] | None = None  # 成功开启时读入的（仓库, 配置问题）
        self.view = {"repo": None, "problem": "", "checked": None, "loaded": False}  # 看板显示用：整个替换，不原地改
        self.boot = None  # 等启动尝试失败再发布，避免后台线程抢在开启前误报
        self.attempted = self.starting = False
        self._enable, auto.enable = auto.enable, self.enable

    def startup(self) -> None:
        """只由 web.main 调用一次。失败留在看板上，不影响 HTTP 服务启动。"""
        a = self.auto
        if self.attempted or a.lockfile is None:
            return
        self.attempted = self.starting = True
        try:
            a.enable(True)
        except Exception as e:
            with a.cond:
                a._off(str(e) or type(e).__name__)
        finally:
            self.starting = False

    def enable(self, on: bool, rules: flow.Rules | None = None) -> dict:
        """开关（代替 auto.enable）。打开时先定下规则提交，notify.toml 和 auto.toml 都从它读（锁外、调起任何 CLI 之前），开关真的
        打开了才换上这份缓存；打开失败、关闭都不动缓存。提醒的配置有问题只在看板提示、不发，不挡开关。"""
        config = None
        try:
            if on:
                rules = rules or flow.rules(self.auto.git)
                config = read_config(rules), ""
        except Exception as e:  # 格式不对、没提交、git 出错
            config = None, str(e)[:400] or type(e).__name__
        try:
            result = self._enable(on, rules)  # rules 没定下来（例如 flow.toml 不合格）时它自己重读，报出原因
        except Exception as e:
            if self.starting and str(e) != restart.UNCONFIGURED and restart.pending(self.auto):
                self.boot = config
            raise
        if config:
            self.config, self.view = config, {**self.view, "repo": config[0], "problem": config[1], "loaded": True}
            with self.auto.cond:  # 后台线程立即按新配置检查
                self.auto.cond.notify_all()
        return result

    def status(self) -> dict:
        return {**self.view, "owner": self.auto.lockfile is not None}

    def start(self) -> None:
        threading.Thread(target=self._loop, name="nexus-notify", daemon=True).start()

    def close(self) -> None:
        with self.auto.cond:
            self.closed = True
            self.auto.cond.notify_all()

    def _loop(self) -> None:
        while True:
            self.sync()
            with self.auto.cond:
                if not self.closed:
                    self.auto.cond.wait(self.interval)
                if self.closed:
                    return

    def sync(self) -> None:
        """检查一次：需要提醒、还没开过 issue 的事件各开一条，已解除的关掉。任何错误都只记在看板上，不抛出、不影响自动流转。"""
        if self.closed or self.auto.lockfile is None:  # 另一个看板实例负责这个项目（它来发）
            return
        config = self.config  # 只用开启时读入的缓存，这里从不读 HEAD
        only = restart.KEY if config is None and self.boot else None  # T-032：开关打开之前只开看板重启这一条
        repo, problem = config or self.boot or (None, "")
        try:
            if repo:
                self._sync(repo, only)
        except Exception as e:  # gh 没装、没登录、超时、网络、仓库不对……都只提示
            if not isinstance(e, (NexusError, OSError, ValueError, subprocess.SubprocessError)):
                log.exception("GitHub 提醒出错")
            problem = str(e)[:400] or type(e).__name__
        self.view = {"repo": repo, "problem": problem, "checked": db.now(), "loaded": config is not None}

    def _sync(self, repo: str, only: str | None = None) -> None:
        events, unknown = self._events()
        events = {k: v for k, v in events.items() if only in (None, k)}  # only：只开这一条，不关任何 issue（T-032）
        sent = s if (s := self._read())["repo"] == repo else {"repo": repo, "open": {}}  # 换了仓库：旧仓库里的 issue 不再碰
        opened = sent["open"]
        for key in [k for k in opened if not only and k not in events and not (unknown and k.startswith(("paused:", "error:")))]:
            try:
                self._gh("PATCH", f"repos/{repo}/issues/{opened[key]}", {"state": "closed", "state_reason": "completed"})
            except NexusError as e:  # 人已经把它删了（404 / 410）就当关过了，别的错误下次再试
                if not re.search(r"\(HTTP 4(04|10)\)", str(e)):
                    raise
            del opened[key]
            self._write(sent)
        new = [k for k in events if k not in opened]
        if new and self._gh("GET", f"repos/{repo}").get("private") is not True:
            raise NexusError(f"{repo} 不是私有仓库（或者当前 gh 登录的账号看不到它）：不发")
        for key in new:
            number = self._gh("POST", f"repos/{repo}/issues", {"title": events[key][0], "body": events[key][1]}).get("number")
            if type(number) is not int or number <= 0:
                raise NexusError(f"gh 开 issue 后没有返回 issue 号（{number!r:.40}）")
            opened[key] = number
            self._write(sent)

    def _events(self) -> tuple[dict[str, tuple[str, str]], bool]:
        """现在需要人工处理的事件 {键: (标题, 正文)}。第二项为 True 表示计数文件读不了：哪些任务暂停着不清楚，已开的「已暂停」先不关。"""
        a, name, now = self.auto, self.auto.project.name, datetime.now().astimezone().isoformat(timespec="seconds")
        with a.cond:
            enabled, halt, limit, runs, tests = a.enabled, a.halt, a.settings.daily_runs, a._runs(), a.settings.tests
            try:
                paused = a._load()["paused"]  # 只读文件，不改 a.state
            except NexusError:
                paused = None
        with db._read(a.db) as conn:
            rows = conn.execute("SELECT id, status, title, approve_manifest FROM tasks").fetchall()
        tasks = {db.fmt_id(r["id"]): (r["status"], r["title"]) for r in rows}
        # 配置了 [tests] 的项目，全量测试通过后才提醒等你确认（T-068）；没测成的由「已暂停」提醒
        ready = [db.fmt_id(r["id"]) for r in rows if r["status"] == "approve" and (not tests or checks.passed(a.db, a.git, r))]
        events = {}

        def add(key: str, event: str, tid: str | None = None, reason: str | None = None, title: bool = True) -> None:
            event = say(event)
            lines = (("项目：{0}", name), ("任务：{0}", tid), ("任务标题：{0}", tid and title and tasks[tid][1]), ("事件：{0}", event), ("时间：{0}", now), ("原因：{0}", reason and say(reason)))
            events[key] = (f"[{name}] {tid + ' ' if tid else ''}{event}", "\n".join("- " + say(line).replace("{0}", value) for line, value in lines if value))

        for tid in ready:
            add(f"approve:{tid}", "等你确认", tid)
        for tid, reason in (paused or {}).items():
            if tid in tasks and tasks[tid][0] != "done":  # 认不出的调用出错单独一种提醒（T-031，正文只有生成的字段），「继续」后关闭
                err = reason.startswith(quota.ERROR)
                add(f"{'error' if err else 'paused'}:{tid}", quota.ERROR if err else "已暂停", tid, fixed(reason, PAUSES), not err)
        for agent, until in quota.active(a.db).items():  # 恢复时间一过就不在这里：自动关闭；恢复时间变了换一条
            if spend.state(a.root, agent)["api"]:  # 改用 API 的不看会员额度（T-142）
                continue
            local = until.astimezone()
            add(f"quota:{agent}:{local:%Y%m%d%H%M}", f"{quota.NAMES[agent]} 额度用完，预计 {local:%H:%M} 恢复", reason=QUOTA)
        if enabled and runs >= limit:
            add(f"daily:{date.today().isoformat()}", "已达每日调用上限", reason=f"今天的自动调用次数已达上限（{limit} 次），明天恢复")
        if not enabled and halt and not halt.startswith("已立即停止"):  # 立即停止是人自己点的，不提醒
            add("halt", "自动流转已停下", reason=fixed(halt, HALTS))
        failed = self.boot and not self.config and restart.pending(a)
        with a.cond:
            item = a.boot_claim and restart.detail(a)
        if item and item["claim"] == a.boot_claim:
            why = f"{scheduler.LABEL[item['role']]}已中断，请确认旧会话已结束，在看板点「释放并继续」"
            add(restart.KEY, restart.EVENT if failed else "自动流转中断，等待处理", item["task"], (restart.REASON + "。" if failed else "") + why, False)
        elif failed:
            add(restart.KEY, restart.EVENT, reason=restart.REASON)
        return events, paused is None

    def _read(self) -> dict:
        path = self.auto.dir / "notify.json"
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"repo": "", "open": {}}
        except (OSError, ValueError) as e:
            data = e
        if not (isinstance(data, dict) and set(data) == {"repo", "open"} and isinstance(data["repo"], str)
                and isinstance(data["open"], dict) and all(KEY.fullmatch(k) and type(v) is int and v > 0 for k, v in data["open"].items())):
            raise NexusError(f"{path} 读不了或内容异常（{data if isinstance(data, Exception) else '格式不对'}）：不知道开过哪些 issue，"
                             "先不发；请检查它，或删除它（删除后仍需提醒的事件会重新开 issue）")
        return data

    def _write(self, sent: dict) -> None:
        tmp = self.auto.dir / "notify.json.tmp"
        tmp.write_text(json.dumps(sent, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.auto.dir / "notify.json")

    def _argv(self) -> list[str]:
        exe, problem = agents.locate("gh", (self.auto.project,))  # 与调起 CLI 同一套解析：项目、安装目录、当前目录里的 gh 不可信
        if problem or not exe:
            raise NexusError(problem or "找不到 gh 命令（GitHub 官方命令行）：请安装，并用 gh auth login 登录")
        return [exe]

    def _gh(self, method: str, path: str, body: dict | None = None) -> dict:
        """gh api 调一次 GitHub 接口，返回 JSON 对象；失败抛 NexusError。"""
        argv = [*self._argv(), "api", "--method", method, path, *(["--input", "-"] if body is not None else [])]
        env = {**os.environ, "GH_PROMPT_DISABLED": "1", "GH_NO_UPDATE_NOTIFIER": "1", "NO_COLOR": "1"}
        p = subprocess.run(argv, input=json.dumps(body or {}, ensure_ascii=False).encode("utf-8") if body is not None else b"",
                           capture_output=True, timeout=TIMEOUT, cwd=self.auto.dir, env=env)
        if p.returncode:
            err = p.stderr.decode("utf-8", "replace").strip() or p.stdout.decode("utf-8", "replace").strip()
            raise NexusError(f"gh api {method} {path} 失败（退出码 {p.returncode}）：{err[-300:] or '无输出'}")
        data = json.loads(p.stdout or b"{}")
        return data if isinstance(data, dict) else {}


def mount(app: FastAPI, auto: scheduler.Auto) -> Notifier:
    """看板启动时调用：只有持有项目文件锁的实例起后台线程；GET /api/auto/notify 只读内存，没有副作用。"""
    notifier = Notifier(auto)
    app.get("/api/auto/notify")(notifier.status)
    app.router.on_shutdown.append(notifier.close)
    if auto.lockfile is not None:
        notifier.start()
    return notifier
