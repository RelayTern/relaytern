"""API 接入：本人在设置页添加、修改、换密钥、删除（T-140）；用它启动官方的 claude 或 codex（T-141）。谁用哪个接入、每天花了多少在 spend.py（T-142），
填了接口地址的怎么启动在 compat.py（T-143）。这里不直接调用模型接口。

数据在 <数据目录>/api/api.db，用同一个数据目录的看板共用。API 密钥用 Windows 的 DPAPI 按当前用户加密后才写进去；不是 Windows、加密失败时
不保存，绝不存明文。以本人 Windows 账号运行的程序都能解开，它挡的是别的账号，以及把文件拷到别的电脑上。
密钥原文只有 reveal() 和 spend.Paid 会解开，只放进那一次启动的环境变量（launch），不进命令参数；接口只给最后 4 位，报错和安全事件里只有名字和项目名。
只有本人能改（auth.TABLE）。文件损坏、被占用时只有这几个接口报错，看板照常启动，会员登录方式不受影响。"""

from __future__ import annotations

import ctypes
import dataclasses
import os
import re
import sqlite3
import threading
import tomllib
from contextlib import closing, contextmanager, suppress
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Request

from nexus import auto_config, compat, sandbox, spend
from nexus.chat import agents, config
from nexus.db import NexusError, now

WINDOWS = os.name == "nt"
BUSY_SEC, NAME_MAX, USD_MAX = 5, 20, 1_000_000  # 等别的看板写完最多多久；名字的字数；金额的上限（挡住误填）
CLIS = {"claude": "Claude Code", "codex": "Codex"}
PRICES = {"input": "输入单价", "cached": "缓存输入单价", "output": "输出单价"}  # 每百万 token 多少美元，Codex 和填了接口地址的才要填
KEY = re.compile(r"[!-~]{20,512}")  # 没有空格的可见 ASCII。太短的不收：最后 4 位会显示出来
MODEL = re.compile(r"[A-Za-z0-9._:/][A-Za-z0-9._:/-]{0,99}")  # 以后要放进命令行参数，所以不能以 - 开头
SECRET = re.compile(r"sk-|nxk_", re.I)  # 名字和模型名会显示出来，不能误填成密钥
SAFE = "会员登录方式不受影响。"
KEPT = "这次什么都没改：密钥、设置和今天占用的额度都还是原来的。"  # 换密钥、修改接入时有一步没做成（T-149）
DAMAGED = {sqlite3.SQLITE_ERROR, sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}  # 表的结构不对、内容损坏、不是数据库
SCHEMA = """CREATE TABLE IF NOT EXISTS connections(
  id INTEGER PRIMARY KEY AUTOINCREMENT,  -- 删掉以后编号不再用
  name TEXT NOT NULL UNIQUE COLLATE NOCASE, cli TEXT NOT NULL,
  model TEXT NOT NULL,                   -- 空串：用原来配置的模型
  daily_usd REAL NOT NULL, input REAL, cached REAL, output REAL,
  secret BLOB NOT NULL, last4 TEXT NOT NULL,  -- DPAPI 加密后的密钥；最后 4 位
  created TEXT NOT NULL)"""
ADDRESS = "ALTER TABLE connections ADD COLUMN base_url TEXT NOT NULL DEFAULT ''"  # 接口地址，空串是官方（T-143）。以前建的表没有这一列
COLUMNS = "id, name, cli, model, daily_usd, input, cached, output, secret, last4, created"  # 逐列写出来：表不对时，没有内容也会报错


def _addressed(conn: sqlite3.Connection) -> bool:
    return any(c["name"] == "base_url" for c in conn.execute("PRAGMA table_info(connections)"))


def rows(conn: sqlite3.Connection, where: str, args: tuple = ()) -> list[sqlite3.Row]:
    """按 where 查接入，每一项都有 base_url：以前建的表里没有，当作官方。"""
    address = "base_url" if _addressed(conn) else "'' AS base_url"
    return conn.execute(f"SELECT {COLUMNS}, {address} FROM connections {where}", args).fetchall()


# ---------- 加密 ----------


class _Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def _dpapi(name: str, data: bytes) -> bytes:
    """name 是 CryptProtectData 或 CryptUnprotectData，两个函数的参数形式相同。失败时抛 OSError，只带错误码。"""
    call, free = getattr(ctypes.WinDLL("crypt32", use_last_error=True), name), ctypes.WinDLL("kernel32").LocalFree
    call.argtypes = [ctypes.POINTER(_Blob), *[ctypes.c_void_p] * 4, ctypes.c_uint32, ctypes.POINTER(_Blob)]
    free.argtypes, free.restype = [ctypes.c_void_p], ctypes.c_void_p
    buffer, out = ctypes.create_string_buffer(data, len(data)), _Blob()
    if not call(_Blob(len(data), ctypes.addressof(buffer)), None, None, None, None, 0x1, out):  # CRYPTPROTECT_UI_FORBIDDEN；不带 LOCAL_MACHINE，只限当前用户
        raise OSError(f"错误码 {ctypes.get_last_error()}")
    try:
        return ctypes.string_at(out.data, out.size)
    finally:
        free(out.data)


def encrypt(key: str) -> bytes:
    if not key:  # 本机接口可以不填密钥
        return b""
    if not WINDOWS:
        raise NexusError("API 密钥要用 Windows 的加密功能保存，这台电脑不是 Windows，没有保存。")
    try:
        secret = _dpapi("CryptProtectData", key.encode("ascii"))
        if decrypt(secret) != key:  # 存下去之前先确认解得开
            raise OSError("加密后解不开")
    except (OSError, ValueError) as e:
        raise NexusError(f"Windows 没能加密 API 密钥（{e if type(e) is OSError else type(e).__name__}），没有保存。请重新登录 Windows 后再试。{SAFE}") from None
    return secret


def decrypt(secret: bytes) -> str:
    """解不开时抛 OSError 或 ValueError。"""
    if not WINDOWS or not isinstance(secret, bytes):
        raise ValueError("解不开")
    return _dpapi("CryptUnprotectData", secret).decode("ascii") if secret else ""


# ---------- 核对填写的内容 ----------


def _usd(value: object) -> bool:  # NaN、无穷大、true、文字都不算
    return type(value) in (int, float) and 0 < value <= USD_MAX


def _key(value: object, *shown: str, url: str = "") -> str:
    """shown：会显示出来的名字和模型名，和接口地址 url 一样，里面不能有密钥。本机接口可以不填。报错里不带填写的内容。"""
    if value in (None, "") and compat.local(url):
        return ""
    key = value.strip() if isinstance(value, str) else ""
    if not KEY.fullmatch(key):
        raise NexusError("API 密钥：要填官网给的完整密钥，20 到 512 个字符，中间没有空格")
    if any(key.lower() in text.lower() for text in (*shown, url)):
        raise NexusError("名字、模型名和接口地址会显示出来，里面不能有 API 密钥")
    return key


def _fields(data: dict, cli: object, url: object) -> dict:
    """名字、模型名、上限和单价，对应表里的列；有不对的就把每一项都写出来。url 是接口地址，空串是官方。"""
    name, model, daily, prices = (data.get(k) for k in ("name", "model", "daily_usd", "prices"))
    name, model = " ".join(name.split()) if isinstance(name, str) else "", model.strip() if isinstance(model, str) else model
    bad = []
    if not 0 < len(name) <= NAME_MAX or not name.isprintable():
        bad.append(f"名字：要填，最多 {NAME_MAX} 个字")
    if model not in (None, "") and not (isinstance(model, str) and MODEL.fullmatch(model)):
        bad.append("模型名：只能有字母、数字和 . _ : / -，不能以 - 开头，最多 100 个字符")
    if url != "":
        bad += [f"接口地址：{why}"] if (why := compat.problem(url)) else []
        bad += [] if model else ["模型名：填了接口地址就要填"]
    bad += [f"{label}：这里会显示出来，不能填密钥" for label, text in (("名字", name), ("模型名", model)) if isinstance(text, str) and SECRET.match(text)]
    if not isinstance(cli, str) or cli not in CLIS:
        bad.append(f"给谁用：只能是 {' / '.join(CLIS)}")
    if not _usd(daily):
        bad.append(f"每日费用上限：要填大于 0、不超过 {USD_MAX} 的数字（美元）")
    if cli == "codex" or url != "":
        prices = prices if isinstance(prices, dict) else {}
        bad += [f"{label}：要填大于 0、不超过 {USD_MAX} 的数字（每百万 token 多少美元）" for k, label in PRICES.items() if not _usd(prices.get(k))]
    elif prices is not None:
        bad.append("单价：只有给 Codex 用的才填，或者填了接口地址")
    if bad:
        raise NexusError("；".join(bad))
    return {"name": name, "model": model or "", "daily_usd": daily, **{k: (prices or {}).get(k) for k in PRICES}}


# ---------- 保存 ----------


class Store:
    def __init__(self, data: Path, record=lambda action, detail: None, chat=None):
        """record(事件, 说明)：记进操作时所在看板的任务库，写不进去就抛出，这次什么都没做。这里不打开文件：它坏了看板也要能启动。chat：这个看板的群聊。"""
        self.path, self.record, self.chat, self.trying = Path(data) / "api" / "api.db", record, chat, threading.Lock()

    @contextmanager
    def _open(self, write: bool = False, renew: int = 0):
        """write 时是一个写事务，中途出错等于没做；读的时候不新建文件。读写出错换成中文说明。renew：在同一个事务里放开这个接入今天占用的额度。"""
        try:
            if write:
                self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)  # Windows 上只有本人、管理员和系统能进
            target = self.path if write else f"{self.path.resolve().as_uri()}?mode=ro"
            with closing(sqlite3.connect(target, uri=not write, timeout=BUSY_SEC, isolation_level=None)) as conn:
                conn.row_factory = sqlite3.Row
                if write:
                    conn.execute("PRAGMA secure_delete=ON")  # 删掉和换掉的内容用 0 盖掉
                    spend.begin(conn, self.path.parents[1], renew) if renew else conn.execute("BEGIN IMMEDIATE")
                    conn.execute(SCHEMA)
                    if not _addressed(conn):
                        conn.execute(ADDRESS)
                yield conn
                if write:
                    conn.execute("COMMIT")
        except (sqlite3.Error, OSError) as e:
            code = getattr(e, "sqlite_errorcode", sqlite3.SQLITE_ERROR if isinstance(e, sqlite3.Error) else sqlite3.SQLITE_CANTOPEN) & 0xFF
            raise NexusError(f"API 接入的文件 {self.path} 内容损坏（{type(e).__name__}）：请关掉看板，删掉这个文件，再重新添加。{SAFE}{KEPT if renew else ''}" if code in DAMAGED else
                             f"现在读写不了 API 接入的文件 {self.path}{'，或者旁边的费用记录 spend.db' if renew else ''}（{type(e).__name__}）："
                             f"可能正被别的程序占用，或者没有权限，请稍后重试。{SAFE}{KEPT if renew else ''}") from None

    def _note(self, action: str, detail: str) -> None:
        """换密钥、修改接入的最后一步，后面只剩提交。"""
        try:
            self.record(action, detail)
        except NexusError as e:
            raise NexusError(f"{e}{KEPT}") from None

    @staticmethod
    def _row(conn: sqlite3.Connection, conn_id: int) -> sqlite3.Row:
        if not (found := rows(conn, "WHERE id=?", (conn_id,))):
            raise NexusError("没有这个 API 接入，可能已经删除，请刷新页面。")
        return found[0]

    @staticmethod
    def _unused(conn: sqlite3.Connection, name: str, conn_id: int = 0) -> None:
        if conn.execute("SELECT 1 FROM connections WHERE name=? AND id!=?", (name, conn_id)).fetchone():
            raise NexusError(f"名字：已经有叫「{name}」的 API 接入，请换一个")

    @staticmethod
    def _problem(row: sqlite3.Row) -> str:
        with suppress(OSError, ValueError):
            if decrypt(row["secret"]) or compat.local(row["base_url"]):
                return ""
        return "这个密钥现在解不开：可能换过 Windows 账号，或者内容损坏。请换一次密钥。" + SAFE

    def listing(self) -> dict:
        """给页面看的：密钥只有最后 4 位；problem 是密钥解不开的原因。"""
        if not self.path.exists():
            return {"connections": []}
        with self._open() as conn:  # 别的看板正在第一次建这个文件时，表还没有
            made = conn.execute("SELECT 1 FROM sqlite_master WHERE name='connections'").fetchone()
            return self._shown(conn) if made else {"connections": []}

    def _shown(self, conn: sqlite3.Connection) -> dict:
        """换密钥、修改接入在提交之前就取好：提交以后再去读，读不了时会把已经做成的报成失败。"""
        return {"connections": [{**{k: r[k] for k in ("id", "name", "cli", "model", "daily_usd", "last4", "created", "base_url")},
                                 "prices": {k: r[k] for k in PRICES} if r["cli"] == "codex" or r["base_url"] else None, "problem": self._problem(r)} for r in rows(conn, "ORDER BY id")]}

    def reveal(self, conn_id: int) -> str:
        """密钥原文，只给启动命令行工具用。不能放进命令参数、日志、事件和接口的回应。"""
        with self._open() as conn:
            row = self._row(conn, conn_id)
        if problem := self._problem(row):
            raise NexusError(f"「{row['name']}」：{problem}")
        return decrypt(row["secret"])

    def add(self, data: Body) -> dict:
        fields = _fields(data, cli := data.get("cli"), url := compat.clean(data.get("base_url")))
        key = _key(data.get("key"), fields["name"], fields["model"], url=url)
        if url and data.get("confirmed") is not True:
            raise NexusError("确认：代码和对话会发送给这个地址的服务方，要先勾选确认才能保存")
        row = {**fields, "cli": cli, "base_url": url, "secret": encrypt(key), "last4": key[-4:], "created": now()}
        with self._open(write=True) as conn:
            self._unused(conn, row["name"])
            conn.execute(f"INSERT INTO connections({', '.join(row)}) VALUES ({', '.join('?' * len(row))})", tuple(row.values()))
            self.record("api_add", f"添加 API 接入「{row['name']}」")
        return self.listing()

    def edit(self, conn_id: int, data: Body) -> dict:
        """改名字、模型名、上限和单价。给谁用、接口地址不能改：密钥只属于原来的那一家，要另外添加。"""
        with self._open(write=True, renew=conn_id) as conn:
            old = self._row(conn, conn_id)
            if data.get("cli", old["cli"]) != old["cli"]:
                raise NexusError("给谁用：添加以后不能改，请另外添加一个")
            if compat.clean(data.get("base_url", old["base_url"])) != old["base_url"]:
                raise NexusError("接口地址：添加以后不能改，请另外添加一个")
            fields = _fields(data, old["cli"], old["base_url"])
            self._unused(conn, fields["name"], conn_id)
            with suppress(OSError, ValueError):  # 解不开的没法比较，照常可以改
                _key(decrypt(old["secret"]), fields["name"], fields["model"], url=old["base_url"])
            conn.execute(f"UPDATE connections SET {', '.join(f'{k}=?' for k in fields)} WHERE id=?", (*fields.values(), conn_id))
            shown = self._shown(conn)
            self._note("api_edit", f"修改 API 接入「{old['name']}」" + (f"，改名为「{fields['name']}」" if fields["name"] != old["name"] else ""))
        return shown

    def change_key(self, conn_id: int, data: Body) -> dict:
        with self._open(write=True, renew=conn_id) as conn:
            old = self._row(conn, conn_id)
            key = _key(data.get("key"), old["name"], old["model"], url=old["base_url"])
            conn.execute("UPDATE connections SET secret=?, last4=? WHERE id=?", (encrypt(key), key[-4:], conn_id))
            shown = self._shown(conn)
            self._note("api_key", f"更换 API 接入「{old['name']}」的密钥")
        return shown

    def delete(self, conn_id: int) -> dict:
        with self._open(write=True) as conn:
            row = self._row(conn, conn_id)
            spend.unused(self.path.parents[1], row)
            conn.execute("DELETE FROM connections WHERE id=?", (conn_id,))
            self.record("api_delete", f"删除 API 接入「{row['name']}」")
        return self.listing()

    def use(self, data: Body) -> dict:
        return spend.choose(self, data)

    def attempt(self, conn_id: int) -> dict:
        """「试一下」：在空目录里问一句固定的话，不带 MCP，不能改文件，用群聊配置里通用群的只读命令。同样看每日上限、记费用。没有启动时抛 NexusError。"""
        if not self.trying.acquire(blocking=False):
            raise NexusError("正在试一个 API 接入，请等它结束再点。")
        base, untrusted = self.path.parent / f"try-{os.urandom(4).hex()}", (self.chat.project, self.chat.home)
        try:
            with self._open() as conn:
                row = self._row(conn, conn_id)
            sources = [d for d in (self.chat.raw, tomllib.loads(config.DEFAULT.read_text(encoding="utf-8"))) if d]
            member = next(m for d in sources for m in config.parse(d, "general").members.values() if m.format == row["cli"])
            if member.command[0] == "claude":
                member = dataclasses.replace(member, compact_window=auto_config.project_window(self.chat.project))
            with spend.Paid(self.path.parents[1], row, "general", work := base / "work", *untrusted, TRY_SEC, "试一下") as call:
                self.record("api_try", f"试一下 API 接入「{row['name']}」")
                res = call.invoke(call.member(dataclasses.replace(member, timeout_sec=TRY_SEC)),
                                  "这是一次连接测试，不要使用任何工具，只回复两个字：成功", work, untrusted=untrusted)
            return {"ok": True, "text": res.text[:200], "usage": res.usage, "cost_usd": call.usd, "duration_ms": res.duration_ms}
        except (agents.CliError, OSError) as e:
            return {"ok": False, "reason": compat.reason(str(e), row["base_url"]), "detail": str(e)[-500:]}
        finally:
            sandbox._clean(base)
            self.trying.release()


CHECK_SEC, TRY_SEC = 60, 120  # 以下用接入启动命令行工具（T-141）。核对时每条命令、「试一下」那次调用的上限（秒）
LOWEST = {"claude": (2, 1, 251), "codex": (0, 180, 0)}  # 更早的 Claude Code 清理得不全；Codex 是本项目用过的版本，支不支持另外核对
POLICY = "shell_environment_policy.ignore_default_excludes="  # false：Codex 运行的命令拿不到名字里有 KEY、SECRET、TOKEN 的变量
LOCAL = ("exec --json --sandbox read-only --skip-git-repo-check --ephemeral --disable plugins --disable apps "  # 核对用：不重试，接口另外换成本机的假接口
         "-c model_providers.nexus.request_max_retries=0 -c model_providers.nexus.stream_max_retries=0").split()


def launch(cli: str, key: str, cwd: Path, home: Path, project: Path, install: Path, url: str = "", model: str = "") -> tuple[dict[str, str], tuple[str, ...]]:
    """核对本机的 cli 能不能安全地用 API 密钥，返回（只给这一次启动的环境变量，追加在命令末尾的参数）；不能就抛 NexusError。
    核对时运行的命令不调用模型，也不带真的密钥。cwd、home 没有就新建；home 给 Codex 当 CODEX_HOME，里面没有会员登录可以退回去用，也没有用户配置的 MCP。
    project 是这个看板的项目：cwd 不在里面，也要看它的 Claude 设置文件。install 是 Nexus 安装目录，和 project 一样，里面的程序不能用。
    url 是接口地址，空串是官方；填了的时候 model 是它的模型名（T-143）。"""
    name, (exe, problem), own = CLIS[cli], agents.locate(cli, (cwd, project, install)), {"CODEX_HOME": str(home)} if cli == "codex" else {}
    if problem or not exe:
        raise NexusError(f"{problem or f'找不到 {cli} 命令，请先安装 {name}'}。没有启动。")
    try:
        for folder in (cwd, home):
            folder.mkdir(parents=True, exist_ok=True)
        call = lambda *args, **env: sandbox._call([exe, *args], cwd, own | env, CHECK_SEC, lambda make: make())  # noqa: E731  返回（退出码，输出，错误输出）
        code, out, _ = call("--version")
        found = re.search(rb"(\d+)\.(\d+)\.(\d+)", b"" if code else out)
        if not found or tuple(map(int, found.groups())) < LOWEST[cli]:
            raise NexusError(f"{name} 的版本{f'是 {found[0].decode()}，太旧' if found else '认不出来'}，没有启动。用 API 至少要 {'.'.join(map(str, LOWEST[cli]))}，请先升级。")
        if cli == "claude":
            compat.settings((cwd, project), url)
            return compat.claude(url, key, model) if url else {"ANTHROPIC_API_KEY": key, "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "1"}, ()
        # 不认识的配置项会被忽略，所以要看两次：写对时能运行，类型写错时报错，才说明这个版本认识它
        if call("-c", POLICY + "false", "features", "list")[0] or not call("-c", POLICY + "nexus", "features", "list")[0]:
            raise NexusError(f"不能确认这个版本的 {name}（{found[0].decode()}）支持 {POLICY[:-1]}，它运行的命令可能拿到密钥。没有启动，请先升级。")
        var, server = (compat.KEY, compat.responses) if url else ("CODEX_API_KEY", lambda at: compat.provider(at, "requires_openai_auth=true"))
        if not agents.key_used(lambda fake, at: call(*LOCAL, *server(at), "ping", **{var: fake}, NO_PROXY="127.0.0.1")):
            raise NexusError(f"不能确认这个版本的 {name}（{found[0].decode()}）支持 {var}：用假密钥在本机核对时，codex exec 没有用它。没有启动，请先升级。")
        env, extra = (compat.codex(url, key), compat.responses(url, bool(key))) if url else ({"CODEX_API_KEY": key}, ())
        return {**own, **env}, (*extra, "-c", POLICY + "false")
    except (agents.CliError, sandbox.Timeout, OSError) as e:
        raise NexusError(f"启动 {name} 之前的核对没有做完（{type(e).__name__}），没有启动。请检查数据目录的权限，并在终端运行 {cli} --version 看看。") from None


async def _body(request: Request) -> dict:
    """自己解析请求体：交给 FastAPI 校验时，格式不对的回应会带上收到的内容，里面可能有密钥。"""
    with suppress(ValueError, RecursionError):
        if isinstance(data := await request.json(), dict):
            return data
    raise NexusError("请求的格式不对，要是一个 JSON 对象。")


Body = Annotated[dict, Depends(_body)]


def mount(app: FastAPI, data: Path, record, chat) -> Store:
    store = app.state.api = Store(data, record, chat)
    app.get("/api/connections")(store.listing)
    app.post("/api/connections")(store.add)
    app.post("/api/connections/use")(store.use)  # Claude Code、Codex 各用会员登录还是哪个接入（T-142）
    app.post("/api/connections/{conn_id}/edit")(store.edit)
    app.post("/api/connections/{conn_id}/key")(store.change_key)
    app.post("/api/connections/{conn_id}/delete")(store.delete)
    app.post("/api/connections/{conn_id}/try")(store.attempt)
    return store
