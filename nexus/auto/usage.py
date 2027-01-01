"""账号额度。每家独立查询、加锁和原子替换快照，所有项目共用。只保存窗口数据和固定错误说明。
快照字段：windows/others 是最近一次成功的数据，at 是它的数据时间；checked 是最近一次查询时间（按它控制查询间隔）；
error 是最近一次查询的失败原因。上次成功的数据可用于显示和判断首次开工，限流（until）只按本次结果和已有限流计算。"""

import contextlib
import json
import os
import re
import subprocess
import threading
import time
from datetime import datetime, timezone

from nexus.auto import globals as shared
from nexus.chat import agents

INTERVAL, TIMEOUT, STALE = 300, 60, 1800  # 实测 Codex 6–9 秒、agy 版本加额度 18–28 秒；TIMEOUT 是每条命令的上限
QUERY = 2 * TIMEOUT + 15  # 一次查询最长占锁时间（agy 首次查版本和额度两条命令，另留收尾余量）：首次查询等锁、提前复查都按它算
ACTIVE = ("codex", "agy")
WINDOWS = ("5h", "weekly")


def _obj(x, *keys):
    """在嵌套对象中取字段。父级缺失或类型不对时返回空对象。"""
    for key in keys:
        x = x.get(key) if isinstance(x, dict) else None
    return x if isinstance(x, dict) else {}


def _window(agent, item):
    item = _obj(item)
    key = {"codex": "usedPercent", "claude": "utilization", "agy": "remaining_fraction"}[agent]
    n = item.get(key)
    reset = None
    with contextlib.suppress(ValueError, TypeError, OverflowError, OSError):
        if agent == "agy":
            at = datetime.fromisoformat(item.get("reset_time"))
            if at.tzinfo:
                reset = at.astimezone(timezone.utc).isoformat()
        elif type(item.get("resetsAt")) is int:
            reset = datetime.fromtimestamp(item["resetsAt"], timezone.utc).isoformat()
    if type(n) not in (int, float) or not 0 <= n <= (100 if agent == "codex" else 1):
        return {"error": f"{key} 缺失或无效", "reset": reset}
    remaining = n if agent == "codex" else n * 100
    if agent != "agy":
        remaining = 100 - remaining
    # 避免 55% 已用显示为剩余 44%。不足 1% 仍保留原值，不能四舍五入成耗尽。
    if 1 <= remaining <= 99:
        remaining = round(remaining, 10)
    return {"remaining": remaining, "reset": reset}


def parse(agent, data):
    """按 tests/fixtures/quota 的 sample 解析，缺失的窗口单独报错。"""
    if agent == "codex":
        limits = _obj(data, "result", "rateLimits")
        slots = [_obj(limits.get(k)) for k in ("primary", "secondary")]
        items = {k: next((s for s in slots if s.get("windowDurationMins") == mins), None)
                 for k, mins in zip(WINDOWS, (300, 10080))}
    elif agent == "claude":
        slots = _obj(data, "rate_limit_info", "unifiedWindows")
        items = {"5h": slots.get("five_hour"), "weekly": slots.get("seven_day")}
    else:
        if _obj(data).get("status") != "SUCCESS":
            return {"error": "usage 命令未返回成功状态"}
        groups = _obj(data, "command", "data").get("groups")
        if not isinstance(groups, list):
            return {"error": "缺少额度分组"}
        result = {}
        for g in groups:
            buckets = _obj(g).get("buckets")
            if isinstance(buckets, list) and isinstance(g.get("name"), str):
                result[g["name"]] = {k: _window(agent, next((b for b in buckets if _obj(b).get("window") == k), None))
                                     for k in WINDOWS}
        gemini = result.pop("Gemini Models", None)
        return {"windows": gemini, "others": result} if gemini else {"error": "缺少 Gemini Models 额度", "others": result}
    return {"windows": {k: _window(agent, item) for k, item in items.items()}}


def _time(x):
    return type(x) in (int, float) and 0 < x < 1e11


def read(root, agent):
    """旧格式（T-066）兼容：失败记录的 at 是查询时间，没有 checked 时用 at 代替。note：Claude 还没运行过，不是失败（T-154）。"""
    with contextlib.suppress(ValueError, RecursionError):
        data = shared._read(root / f"usage-{agent}.json")
        if not data:
            return {"note": "第一次运行后显示"} if agent == "claude" else {"error": "等待查询"}
        if isinstance(data, dict):
            json.dumps(data, allow_nan=False)  # 单家损坏不能让整个看板的 JSON 响应失败
            if "windows" not in data:  # 从没成功过：只有原因，没有数据时间
                ok = isinstance(data.get("error"), str)
                data.setdefault("checked", data.pop("at", None))
            else:
                windows = _obj(data.get("windows"))
                ok = _time(data.get("at")) and all(isinstance(windows.get(k), dict) for k in WINDOWS)
                data.setdefault("checked", data.get("at"))
            if ok and _time(data["checked"]):
                return data
    return {"error": "额度缓存异常"}


def _reset(window):
    with contextlib.suppress(TypeError, ValueError, OverflowError, OSError):
        return datetime.fromisoformat(_obj(window).get("reset")).timestamp()


def wait_first(root, agent, max_used, data=None):
    """返回首次开工要等的原因。看板复用同一份快照，调度时读最新值。"""
    if max_used == 100:
        return None
    window = _obj(read(root, agent) if data is None else data, "windows", "5h")
    left, reset = window.get("remaining"), _reset(window)
    if type(left) in (int, float) and 0 <= left < 100 - max_used and reset is not None and reset > time.time():
        return {"used": 100 - left, "limit": max_used, "reset": window["reset"]}
    return None


def snapshot(root):
    """重置时间已过的窗口不再显示旧数字，标为 expired（已重置，等待更新）。"""
    now, data = time.time(), {a: read(root, a) for a in (*ACTIVE, "claude")}
    for row in data.values():
        if "at" in row:
            row["stale"] = now - row["at"] > STALE
        for windows in (row.get("windows"), *_obj(row.get("others")).values()):
            for key, w in _obj(windows).items():
                if (reset := _reset(w)) is not None and reset <= now:
                    windows[key] = {"reset": w["reset"], "expired": True}
    return data


def _save(root, agent, result, previous=None):
    """成功（有 windows）时整份替换；失败时带上 previous 里上次成功的数据和数据时间。"""
    now = time.time()
    if "windows" in result:
        result = {**result, "at": now}
    elif _obj(previous).get("windows"):
        result = {**result, **{k: previous[k] for k in ("windows", "others", "at") if k in previous}}
    shared._write(root / f"usage-{agent}.json", {**result, "checked": now})


def claude(root, out, problem, stream=False, since=""):
    """两个项目可能同时结束，加锁读改写；since 是调用开始时间。旧 json 命令成功时不冲掉其他项目收到的事件；没带回额度事件时保留上次的数字。"""
    with contextlib.suppress(OSError, ValueError, RecursionError), shared.locked(root / "usage-claude.lock"):
        event = next((o for o in reversed(agents._json_objects(out)) if _obj(o).get("type") == "rate_limit_event"), None)
        previous = read(root, "claude")
        if event:
            _save(root, "claude", shared.newer(parse("claude", event), previous, since))
        elif problem or stream or not previous.get("windows"):
            reason = "未收到 rate_limit_event" if stream else "未启用 stream-json，请检查自动流转配置"
            _save(root, "claude", {"error": "Claude 命令失败，未收到额度事件" if problem else reason}, previous)


def _stamp(exe):
    """程序文件的标记（真实路径、修改时间、大小）；读不到时只用路径。"""
    with contextlib.suppress(OSError, RuntimeError):
        st = os.stat(path := os.path.realpath(exe))
        return path, st.st_mtime_ns, st.st_size
    return exe


def _rpc(proc):
    """stdio 按行握手，忽略通知。拿到响应即结束常驻的 app-server，不等待它自己退出。"""
    def send(**msg):
        proc.stdin.write(json.dumps(msg).encode() + b"\n")
        proc.stdin.flush()

    def receive(number):
        for line in proc.stdout:
            msg = json.loads(line)
            if _obj(msg).get("id") == number:
                if "error" in msg or "result" not in msg:
                    raise agents.CliError("app-server 返回错误")
                return msg
        raise agents.CliError("app-server 未返回结果")

    send(id=1, method="initialize", params={"clientInfo": {"name": "nexus", "version": "0.1.0"}})
    receive(1)
    send(method="initialized")
    send(id=2, method="account/rateLimits/read", params={})
    return receive(2)


class Poller:
    def __init__(self, auto):
        self.root, self.project = auto.root, auto.project
        self.stop = threading.Event()
        self.calls = agents.Calls(threading.Lock())
        self.pending = set()
        self.version = None  # (程序文件标记, 版本号)：看板运行期间只查一次，程序文件变化后重查

    def close(self):
        self.stop.set()
        with self.calls.lock:
            self.calls.cancel()

    def _run(self, name, exe, *args):
        rpc = name == "codex"
        tree = self.calls.start(name, lambda: agents.Tree([exe, *args], self.root, subprocess.PIPE if rpc else subprocess.DEVNULL), 0)
        proc = tree.proc
        try:
            if rpc:
                # 独立排空诊断管道；握手和读取共用一次超时。
                threading.Thread(target=proc.stderr.read, daemon=True).start()
                expired = threading.Event()
                def timeout():
                    expired.set()
                    tree.kill()
                timer = threading.Timer(TIMEOUT, timeout)
                timer.start()
                try:
                    return _rpc(proc)
                finally:
                    timer.cancel()
                    if expired.is_set():
                        raise subprocess.TimeoutExpired(proc.args, TIMEOUT)
            out, _ = agents._communicate(tree, None, TIMEOUT)
            if proc.returncode:
                raise agents.CliError(f"agy 命令失败（退出码 {proc.returncode}）")
            return out.decode("utf-8")
        finally:
            tree.close()
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                proc.wait(timeout=2)
                for pipe in (proc.stdin, proc.stdout, proc.stderr):
                    if pipe:
                        pipe.close()
            with self.calls.lock:
                self.calls.trees.pop(name, None)

    def query(self, name):
        exe, problem = agents.locate(name, (self.project, self.root))
        if not exe or problem:
            return {"error": "找不到可信的 CLI"}
        if name == "codex":
            return parse(name, self._run(name, exe, "app-server"))
        stamp = _stamp(exe)
        if not self.version or self.version[0] != stamp:  # 失败（超时、退出码、无法识别）也按标记记下，同一程序不再重查
            try:
                found = re.search(r"\b(\d+)\.(\d+)\.(\d+)\b", self._run(name, exe, "--version"))
                self.version = stamp, tuple(map(int, found.groups())) if found else "无法识别 agy 版本"
            except Exception as e:
                self.version = stamp, ("agy 版本查询超时" if isinstance(e, subprocess.TimeoutExpired)
                                       else str(e) if isinstance(e, agents.CliError) else "无法识别 agy 版本")
        if isinstance(self.version[1], str):
            return {"error": self.version[1] + "（程序更新或重启看板后重查）"}
        if self.version[1] < (1, 5, 22):
            return {"error": "需要升级 agy 至 1.5.22 或更高版本"}
        return parse(name, json.loads(self._run(name, exe, "usage", "--json")))

    def refresh(self, name, force=False):
        wait = QUERY if name in self.pending else TIMEOUT if force else 0
        lock = shared._lock(self.root / f"usage-{name}.lock", wait)
        if not lock:
            return
        with lock:
            if self.stop.is_set():
                return
            previous = read(self.root, name)
            age = time.time() - previous.get("checked", 0)
            # 上次查询成功、没给重置时间的零额度稍早复查，避免临时限流先于查询到期；失败后照常按 INTERVAL 重查。
            retry = "error" not in previous and any(_obj(w).get("remaining") == 0 and not w.get("reset")
                                                    for w in _obj(previous, "windows").values())
            if not force and 0 <= age < INTERVAL - (QUERY if retry else 0):
                return
            try:
                result = self.query(name)
            except subprocess.TimeoutExpired:
                result = {"error": "查询超时"}
            except agents.CliError as e:
                result = {"error": str(e)}
            except Exception:
                result = {"error": "命令失败或输出格式无效"}
            if not self.stop.is_set():
                from nexus.auto.quota import usage_limit
                result["until"] = usage_limit(result, previous)  # 只看本次结果，保留的旧数字不新增、不延长限流
                _save(self.root, name, result, previous)

    def _loop(self, name):
        while not self.stop.is_set():
            with contextlib.suppress(OSError):
                self.refresh(name)
            self.pending.discard(name)
            self.stop.wait(15)

    def start(self):
        self.pending.update(ACTIVE)
        for name in ACTIVE:
            threading.Thread(target=self._loop, args=(name,), daemon=True, name=f"usage-{name}").start()
