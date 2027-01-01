"""Claude Code 和 Codex 各用会员登录还是某个 API 接入，以及用 API 的每天花了多少（T-142）。自动流转、项目群、通用群和「试一下」都经过这里。任务的调用记录在 calls.py。

- 选择存在 <数据目录>/api/use-<cli>.json，没有这个文件就是会员登录。会员登录的调用原样交给 agents.invoke，参数和环境变量都不变。
  文件读不了、接入不在了、密钥解不开、单价缺失时都不启动，也不自动改回会员登录。
- 费用记在 <数据目录>/api/spend.db，所有项目共用，按接入和本机日期（启动那天）合计。启动前先记一条「正在运行」，结束后补上费用，
  所以看板中途退出也不会漏掉。拿不到用量的按启动时剩下的额度全部用完算，另外计数；
  换密钥、修改接入以后不再占用额度（begin，T-144）。文件损坏时不启动，不当作没花过钱。
- 每日上限只在启动前检查。Claude Code 另带 --max-budget-usd；Codex 中途停不了，几个调用同时运行时也一样，可能超出上限。
- 填了接口地址的接入（T-143，compat.py）：两家都按填的单价算费用，不看命令行工具报告的，所以 Claude Code 也不带 --max-budget-usd。
"""

from __future__ import annotations

import dataclasses
import json
import logging
import math
import os
import sqlite3
import time
import tomllib
from contextlib import closing, contextmanager, suppress
from datetime import date, datetime, timezone
from pathlib import Path

from nexus import api, auto_config, calls, compat, db, sandbox  # api 也导入这里：两边都只在函数里用对方
from nexus.auto import globals as shared
from nexus.chat import agents
from nexus.chat.config import launch_command, number
from nexus.db import NexusError

log = logging.getLogger("nexus.spend")
BUSY_SEC, GRACE_SEC = 5, 600  # 等别的看板写完最多多久；启动前的核对和结束后的清理最多多久，超过就当作看板中断过
LEAST = 0.0001  # 剩下的不到这么多美元就算到了上限（也是 --max-budget-usd 的最小单位）
SCHEMA = """CREATE TABLE calls(
  id INTEGER PRIMARY KEY AUTOINCREMENT, connection INTEGER NOT NULL, day TEXT NOT NULL,
  project TEXT NOT NULL, what TEXT NOT NULL,  -- 哪个看板的项目；做什么用的
  room REAL NOT NULL,                         -- 启动时今天还剩多少美元：拿不到用量时按它算，换密钥、修改接入以后改成 0
  until REAL NOT NULL,                        -- 最晚什么时候结束；过了还没有结果，就当作拿不到用量
  state TEXT NOT NULL, usd REAL)              -- running / done / unknown；done 才有 usd"""
STAY = "没有启动，也不会自动改回会员登录。"
API = "NEXUS_API"  # 用 API 时设成 1：CLI 启动的 nexus MCP 服务看到它，就不再提示会员额度已经限流、建议交还


class Full(NexusError):
    """今天的费用到了上限。不算失败，第二天自动恢复。"""


# ---------- 用会员登录还是哪个接入 ----------


def _choice(root, cli: str) -> Path:
    return Path(root) / "api" / f"use-{cli}.json"


def chosen(root, cli: str) -> tuple[int, str] | None:
    """选的接入（编号，添加时间），会员登录是 None。添加时间用来认出编号相同的另一个接入（api.db 删掉重建过）。"""
    try:
        data = json.loads((path := _choice(root, cli)).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as e:
        data = type(e).__name__
    if data == {"connection": None}:
        return None
    if isinstance(data, dict) and set(data) == {"connection", "created"} and type(data["connection"]) is int and isinstance(data["created"], str):
        return data["connection"], data["created"]
    raise NexusError(f"{path} 读不了或内容不对，不知道 {api.CLIS[cli]} 该用会员登录还是 API。{STAY}请在设置页重新选一次。")


def choose(store: api.Store, data: dict) -> dict:
    """本人在设置页切换，从下一次调用开始生效。和删除接入用同一把锁（api.db 的写事务）；改回会员登录不需要打开 api.db。"""
    cli, made, root = data.get("cli"), data.get("connection"), store.path.parents[1]
    if not isinstance(cli, str) or cli not in api.CLIS or "connection" not in data or not (made is None or type(made) is int):
        raise NexusError(f"cli 只能是 {' / '.join(api.CLIS)}，connection 只能是 API 接入的编号，或者 null（会员登录）。")

    def save(value: dict, name: str) -> None:
        store.record("api_use", f"{api.CLIS[cli]} 改用{name}")  # 写不进任务库时抛出，这次什么都没做
        try:
            path = _choice(root, cli)
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            shared._write(path, value)
        except OSError as e:
            raise NexusError(f"没有切换成：写不了 {path}（{type(e).__name__}），请稍后重试。") from None

    if made is None:
        save({"connection": None}, "会员登录")
    else:
        with store._open(write=True) as conn:
            row = store._row(conn, made)
            if row["cli"] != cli:
                raise NexusError(f"「{row['name']}」是给 {api.CLIS[row['cli']]} 用的，不能给 {api.CLIS[cli]} 用。")
            _ready(row)
            save({"connection": made, "created": row["created"]}, f" API 接入「{row['name']}」")
    return state(root, cli)


def unused(root, row: sqlite3.Row) -> None:
    """删除接入之前调用：正在用的不能删。"""
    if (use := chosen(root, row["cli"])) and use[0] == row["id"]:
        raise NexusError(f"{api.CLIS[row['cli']]} 正在用「{row['name']}」，不能删除。请先把它改回会员登录。")


def _using(root, cli: str) -> sqlite3.Row | None:
    """现在用的接入，会员登录是 None。"""
    if cli not in api.CLIS or (use := chosen(root, cli)) is None:
        return None
    with api.Store(root)._open() as conn:
        found = api.rows(conn, "WHERE id=? AND created=? AND cli=?", (*use, cli))
    if not found:
        raise NexusError(f"{api.CLIS[cli]} 选的 API 接入已经不在了。{STAY}请在设置页重新选一次。")
    return found[0]


def _ready(row: sqlite3.Row) -> None:
    if problem := api.Store._problem(row):
        raise NexusError(f"「{row['name']}」：{problem}")
    url = row["base_url"]
    if url and (compat.problem(url) or not row["model"]):
        raise NexusError(f"「{row['name']}」的接口地址或模型名不对。{STAY}请在设置页另外添加一个接入。")
    if not api._usd(row["daily_usd"]) or (url or row["cli"] == "codex") and not all(api._usd(row[k]) for k in api.PRICES):
        raise NexusError(f"「{row['name']}」的每日上限或单价缺失，算不出花了多少。{STAY}请在设置页修改这个接入。")


# ---------- 费用记录 ----------


@contextmanager
def _file(root, more: str = ""):
    """给出 spend.db 的位置；里面读写它出错时换成中文说明，末尾加上 more。"""
    path = Path(root) / "api" / "spend.db"
    try:
        yield path
    except (sqlite3.Error, OSError) as e:
        damaged = isinstance(e, sqlite3.Error) and getattr(e, "sqlite_errorcode", sqlite3.SQLITE_ERROR) & 0xFF in api.DAMAGED
        raise NexusError(f"费用记录 {path} {'内容损坏' if damaged else '现在读写不了'}（{type(e).__name__}），不知道今天花了多少。用 API 的都不启动，不会当作没花过钱。"
                         + ("请关掉看板检查它；删掉这个文件，今天的费用就从 0 重新算。" if damaged else "可能正被别的程序占用，或者没有权限，请稍后重试。") + more) from None


@contextmanager
def _open(root, write: bool = False):
    """write 时是一个写事务。还没有文件时，只读给 None。损坏的一律报错，不当作 0。"""
    with _file(root) as path:
        if not path.exists():
            if not write:
                yield None
                return
            tmp = path.with_name(f"spend.{os.urandom(4).hex()}.tmp")  # 建好表再改名：别的看板不会看到没有表的文件，那种只可能是损坏
            with closing(sqlite3.connect(tmp)) as conn:
                conn.execute(SCHEMA)
            with suppress(FileExistsError):  # 别的看板先建好了
                os.rename(tmp, path)
            tmp.unlink(missing_ok=True)
        with closing(sqlite3.connect(path if write else f"{path.resolve().as_uri()}?mode=ro", uri=not write, timeout=BUSY_SEC, isolation_level=None)) as conn:
            conn.row_factory = sqlite3.Row
            if write:
                conn.execute("BEGIN IMMEDIATE")
            yield conn
            if write:
                conn.execute("COMMIT")


def _today(conn: sqlite3.Connection | None, row: sqlite3.Row) -> dict:
    """这个接入今天的合计：today 是算得出的费用，unknown 是拿不到用量的次数，freed 是其中不再占用额度的，left 是还剩多少，full 是到没到上限。"""
    usd, held, unknown, freed, running = 0.0, 0.0, 0, 0, 0
    day = (row["id"], date.today().isoformat())
    for c in conn.execute("SELECT state, room, until, usd FROM calls WHERE connection=? AND day=?", day) if conn else ():
        if c["state"] == "running" and (number(c["until"], real=True) or 0) > time.time():
            running += 1
            continue
        if (amount := number(c["usd"] if c["state"] == "done" else c["room"], real=True)) is None:
            raise sqlite3.DatabaseError("金额不对")
        if c["state"] == "done":
            usd += amount
        else:
            unknown, freed, held = unknown + 1, freed + (amount == 0), held + amount
    left = max(row["daily_usd"] - usd - held, 0)
    return {"today": usd, "unknown": unknown, "freed": freed, "running": running, "left": left, "full": left < LEAST}


def begin(conn: sqlite3.Connection, root, made: int) -> None:
    """换密钥、修改接入时用，conn 是 api.db 的写连接：在它上面开始事务，并放开额度。这个接入今天已经拿不到用量的调用不再占用额度，
    次数和算得出的费用不变，还在运行的不算。两个文件在同一个事务里（ATTACH），SQLite 保证一起生效或者一起撤销（T-149）。"""
    with _file(root, api.KEPT) as path:
        if paid := path.exists():
            conn.execute("ATTACH ? AS spend", (str(path),))
    conn.execute("BEGIN EXCLUSIVE")  # 一开始就把两个文件都占住：别人在用时在这里停下，不会等到提交
    if paid:
        with _file(root, api.KEPT):
            conn.execute("UPDATE spend.calls SET room=0 WHERE connection=? AND day=? AND (state='unknown' OR state='running' AND until<=?)",
                         (made, date.today().isoformat(), time.time()))


def state(root, cli: str) -> dict:
    """给页面和调度器看的，不抛出。api：选没选 API（分不清时也是 true）；problem：现在为什么不能启动。会员登录只有这两项。
    model 是接入里填的模型名，空串是用原来配置的。"""
    out = {"api": True, "problem": "", "connection": None, "name": "", "model": "", "full": False}
    try:
        if (row := _using(root, cli)) is None:
            return {"api": False, "problem": ""}
        out |= {"connection": row["id"], "name": row["name"], "model": row["model"], "limit": row["daily_usd"]}
        _ready(row)
        with _open(root) as conn:
            out |= _today(conn, row)
    except NexusError as e:
        out["problem"] = str(e)
    return out


def manual_limit(root, dbp: Path, name: str, automatic: tuple[str, ...]) -> str | None:
    """用 API 的一家还没过期的限流，只看人设的：不看会员额度的查询结果，也不看备注在 automatic 里的（Nexus 识别到会员额度用完时标的）。"""
    with db._read(dbp) as conn:
        row = conn.execute("SELECT limited_until AS until, memo FROM agents WHERE name = ?", (name,)).fetchone()
    live = {}
    for v in (dict(row) if row else {}, shared.limits(root, usage=False).get(name, {})):
        with suppress(TypeError, ValueError):  # 没有设过，或者时间不对
            if v.get("memo") not in automatic and (at := datetime.fromisoformat(v.get("until")).astimezone()) > datetime.now(timezone.utc):
                live[at] = v["until"]
    return live[max(live)] if live else None


def stamp(root) -> list:
    """上面这些有没有变过，给看板的自动刷新用：只看日期和文件的修改时间，不打开。"""
    out = [date.today().isoformat()]
    for path in (*(_choice(root, cli) for cli in api.CLIS), *(Path(root) / "api" / name for name in ("api.db", "spend.db"))):
        with suppress(OSError):
            out.append((path.name, path.stat().st_mtime_ns))
    return out


def recover(root, project: Path) -> None:
    """看板启动、确认这个项目没有别的看板以后调用一次：上次没有结果的调用当作拿不到用量。"""
    if (Path(root) / "api" / "spend.db").exists():
        try:
            with _open(root, write=True) as conn:
                conn.execute("UPDATE calls SET state='unknown' WHERE state='running' AND project=?", (_project(project),))
        except NexusError as e:
            log.warning("%s", e)  # 看板照常启动，用 API 的调用会报同样的原因


def _project(project: Path) -> str:
    return str(Path(project).resolve())


# ---------- 从输出里算费用 ----------


def cost(row, text: str) -> float | None:
    """花了多少美元，完全拿不到用量时是 None。中途停止、超时的输出不完整，按已经输出的算。
    官方的 Claude Code 用它结果里报告的，出错的结果也有。Codex 和填了接口地址的用填的单价算：它报告的输入里包含缓存输入，没报告缓存的按输入价算。"""
    events = [o for o in agents._json_objects(text) if isinstance(o, dict)]
    if row["cli"] == "claude" and not row["base_url"]:
        return max((usd for o in events if o.get("type") == "result" and (usd := number(o.get("total_cost_usd"), real=True)) is not None), default=None)
    turns = (compat.usage(events) if row["cli"] == "claude" else
             [o.get("usage") if isinstance(o.get("usage"), dict) else {} for o in events if o.get("type") == "turn.completed"])
    if row["base_url"] and not any(number(u.get(k)) for u in turns for k in ("input_tokens", "output_tokens")):
        return None  # 有的服务方不报告用量，工具就写 0：不能当作没花钱
    if not turns:
        return None  # 只有报错也一样：从错误文字看不出官网有没有收费
    total = 0.0
    for usage in turns:
        read, wrote = number(usage.get("input_tokens")), number(usage.get("output_tokens"))
        if read is None or wrote is None:
            return None
        cached = min(number(usage.get("cached_input_tokens")) or 0, read)
        total += ((read - cached) * row["input"] + cached * row["cached"] + wrote * row["output"]) / 1_000_000
    return total


def capped(text: str) -> bool:
    """Claude Code 因为 --max-budget-usd 停下的。只认它自己写的结果字段。"""
    return any(isinstance(o, dict) and o.get("type") == "result" and o.get("subtype") == "error_max_budget_usd" for o in agents._json_objects(text))


# ---------- 启动 ----------


class Login:
    """用会员登录的一次调用：什么都不加，什么都不记。"""
    row, label = None, "会员登录"

    def member(self, m):
        return m

    def invoke(self, *args, **kw) -> agents.Result:
        return agents.invoke(*args, **kw)

    def close(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_) -> None:
        self.close()


LOGIN = Login()


class Paid(Login):
    """用 API 接入的一次调用。建立时先看上限、记一条「正在运行」，再核对命令行工具（api.launch），不能启动就抛 NexusError。
    关闭时清理；没有启动过的不留记录。kind 同 Member.kind。"""

    def __init__(self, root, row: sqlite3.Row, kind: str, cwd: Path, project: Path, install: Path, timeout: float, what: str):
        _ready(row)
        self.root, self.row, self.tree, self.usd = root, row, None, None
        self.base, self.label = Path(root) / "api" / f"run-{os.urandom(4).hex()}", f"「{row['name']}」· 没有启动"
        with _open(root, write=True) as conn:
            now = _today(conn, row)
            if now["full"]:
                more = f"，另有 {stuck} 次拿不到用量，按当时剩下的额度全部用完算" if (stuck := now["unknown"] - now["freed"]) else ""
                fix = "密钥、余额或模型名有问题的，改好后换密钥，或者点「修改」再保存一次，拿不到用量的就不再占用额度。" if stuck else ""
                raise Full(f"「{row['name']}」今天的费用到了每日上限（约 ${now['today']:.2f} / ${row['daily_usd']:g}{more}），没有启动，明天自动恢复。"
                           f"今天还要用的话，请本人在设置页调高上限，或者改回会员登录。{fix}")
            self.room, until = now["left"], time.time() + timeout + GRACE_SEC
            self.id = conn.execute("INSERT INTO calls(connection, day, project, what, room, until, state) VALUES (?, ?, ?, ?, ?, ?, 'running')",
                                   (row["id"], date.today().isoformat(), _project(project), what, self.room, until)).lastrowid
        try:
            self.env, self.extra = api.launch(row["cli"], api.decrypt(row["secret"]), cwd, self.base, project, install, row["base_url"], row["model"])
            self.env[API] = "1"
            if row["cli"] == "claude":
                self.extra += () if row["base_url"] else ("--max-budget-usd", f"{math.floor(self.room / LEAST + 1e-6) * LEAST:.4f}")
            elif kind != "general":
                _mcp(cwd, self.base)
        except BaseException:
            self.close()
            raise

    def member(self, m):
        """换上接入里填的模型名，加上 Nexus 自己给的参数。里面没有密钥。"""
        return dataclasses.replace(m, model=self.row["model"] or m.model, extra=(*m.extra, *self.extra))

    def invoke(self, member, prompt: str, cwd: Path, start=lambda make: make(), *args, env=None, **kw) -> agents.Result:
        def begin(make):
            self.tree = start(make)
            return self.tree

        try:
            res = agents.invoke(member, prompt, cwd, begin, *args, env={**(env or {}), **self.env}, **kw)
        finally:
            if self.tree:
                self._finish(getattr(self.tree, "output", (b"",))[0].decode("utf-8", "replace"))
        if self.row["base_url"] and res.usage and "cost_usd" in res.usage:
            res.usage["cost_usd"] = self.usd  # 命令行工具按官方价格估的，换成按单价算的
        return res

    def _finish(self, out: str) -> None:
        self.usd = cost(self.row, out)
        if capped(out):  # 报告的数字可能差一点点：当作用完，不再用零头启动
            self.usd = max(self.usd or 0, self.room)
        self.label = f"「{self.row['name']}」· " + (f"拿不到用量，按 ${self.room:.4f} 算" if self.usd is None else f"约 ${self.usd:.4f}")
        for last in (False, False, True):
            try:
                with _open(self.root, write=True) as conn:
                    conn.execute("UPDATE calls SET state=?, usd=? WHERE id=?", ("unknown" if self.usd is None else "done", self.usd, self.id))
                return
            except NexusError as e:  # 一直写不进去：过了 until 就当作拿不到用量
                if last:
                    log.warning("这次调用的费用没有记下：%s", e)

    def close(self) -> None:
        if self.tree is None:
            with suppress(NexusError), _open(self.root, write=True) as conn:
                conn.execute("DELETE FROM calls WHERE id=? AND state='running'", (self.id,))
        sandbox._clean(self.base)


def _mcp(cwd: Path, home: Path) -> None:
    """用 API 的 Codex 有一个新建的 CODEX_HOME，不信任任何项目，所以不会加载项目的 .codex/config.toml：只把其中的 nexus 服务抄过去，其他设置都不带。"""
    try:
        with suppress(FileNotFoundError):
            server = tomllib.loads((cwd / ".codex" / "config.toml").read_text(encoding="utf-8-sig")).get("mcp_servers", {}).get("nexus")
            if server:
                server["env"] = {**server.get("env", {}), API: "1"}  # Codex 启动 MCP 服务时不传自己的环境变量
                (home / "config.toml").write_text(f"[mcp_servers]\nnexus = {_toml(server)}\n", encoding="utf-8")
    except (OSError, ValueError, AttributeError, TypeError) as e:
        raise NexusError(f"读不了 {cwd / '.codex' / 'config.toml'} 里的 nexus 服务（{type(e).__name__}），没有启动 Codex。") from None


def _toml(value) -> str:
    if isinstance(value, dict):
        return "{" + ", ".join(f"{json.dumps(k, ensure_ascii=False)} = {_toml(v)}" for k, v in value.items()) + "}"
    return "[" + ", ".join(map(_toml, value)) + "]" if isinstance(value, list) else json.dumps(value, ensure_ascii=False)


def start(root, cli: str, kind: str, timeout: float, cwd: Path, project: Path, install: Path, what: str) -> Login:
    """按现在的选择准备一次调用，要用 with 或 close 收尾。到了上限抛 Full，别的原因不能启动抛 NexusError。"""
    row = _using(root, cli)
    return Paid(root, row, kind, cwd, project, install, timeout, what) if row else LOGIN


@dataclasses.dataclass
class Reply(agents.Result):
    model: str = ""  # 这次用的模型名，见 calls.model_of 和 actual


def chat(root, member, prompt: str, cwd: Path, begin, untrusted: tuple[Path, ...], images: tuple[Path, ...]) -> Reply:
    """群聊的一次调用（回复和摘要）。untrusted 是（工作目录，看板的项目，Nexus 安装目录）；root 是 None 时没有数据目录，只用会员登录。"""
    try:
        with start(root, member.format, member.kind, member.timeout_sec, cwd, *untrusted[1:3], "群聊") if root else LOGIN as call:
            if member.command[0] == "claude":
                project = untrusted[1] if len(untrusted) > 1 else cwd
                member = dataclasses.replace(member, compact_window=auto_config.project_window(project))
            res = call.invoke(member := call.member(member), prompt, cwd, begin, untrusted, images)
            return Reply(res.text, res.usage, res.duration_ms, model=calls.model_of(launch_command(member)) or calls.actual(res.out))
    except NexusError as e:
        raise agents.CliError(str(e)) from None


def model(root, member) -> str:
    """群聊成员下一次调用会用的模型名：接入里填的，或者命令里写的。都没有、或者读不出用哪个接入时按命令算。"""
    with suppress(NexusError):
        if root and (row := _using(root, member.format)) and row["model"]:
            return row["model"]
    return calls.model_of(member.command)
