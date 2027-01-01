"""看板登录（T-134）和专用密钥（T-135）。除了 /login 和 /api/ping，所有页面、接口、事件流和图片都要登录；Gate 在路由之前拦下，以后新加的路由也一样。

登录数据在 <数据目录>/auth/，用同一个数据目录的看板（总入口、代管的子看板、单独启动的看板）共用，各自校验：
- owner.key：本人密钥，第一次启动时随机生成。只在本机读取，用来给登录码签名，不经过网络。
- auth.db：登录状态、用过的登录码和专用密钥，都只存 SHA-256。
专用密钥给其他程序用，能做什么由 TABLE 决定；每个请求都重新查一次，所以作废密钥、关掉授权马上生效。
密钥以 nxk_、登录码以 nxc_ 开头，launch.py 写日志前按这两个开头去掉。挡不住以本人 Windows 账号直接运行的程序：它能读 owner.key。"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager, suppress
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from starlette.datastructures import Headers
from starlette.middleware import Middleware
from starlette.requests import HTTPConnection

from nexus.db import VIA, NexusError, Who, now as timestamp
from nexus.lang import translate

LOGIN, PING = "/login", "/api/ping"
OPEN = frozenset({LOGIN, PING})  # 不登录也能访问的只有这两个，按完整路径比较
CODE_SEC, IDLE_SEC = 60, 30 * 24 * 3600  # 登录码多久过期；登录状态多久不用就过期
RENEW_SEC, STREAM_SEC = 3600, 5  # 离上次记下的使用时间超过这么久才更新一次；事件流发送时隔多久重新核对一次登录
PAGE = Path(__file__).parent / "static" / "login.html"
KEY = re.compile(r"nxk_[A-Za-z0-9_-]{43}")
CODE = re.compile(r"nxc_(([0-9]{1,19})\.[A-Za-z0-9_-]{22})\.([0-9a-f]{64})")  # 签名的内容（签发时间.随机数）.签名
EXPIRED = "登录已过期，请双击 start-nexus.bat 重新打开"
BAD_CODE = f"登录链接无效、已经用过或超过 {CODE_SEC} 秒，请双击 start-nexus.bat 重新打开"
BAD_KEY = "密钥无效或已经作废，请让本人在看板的设置页重新生成"
NO_STORE = {"Cache-Control": "no-store"}

ALLOW, OWNER = "allow", "owner"  # 直接允许；始终只有本人能做
GRANTS = {"push": "推送", "project": "新建项目", "limits": "改额度和限流", "parallel": "改并行开关", "board": "重启和关闭看板",
          "sessions": "删除会话", "records": "清空自动流转记录", "accept": "代做人工验收"}  # 本人按密钥逐项授权。accept 没有单独的接口，合并时看（asks.py）
# 会改变状态的接口，专用密钥能不能用：每个都要归进一类，没归类的一律拒绝。* 是一段路径，不写方法的是 POST。本人才能做的和要授权的还要写进 asks.ACTIONS。
# 另外还看请求内容和任务情况的有四处：完成任务（asks.py）、带了人的选择的同步（web.py）、推送到不是私有的仓库（push.py）、添加和新建项目的目录（projects.py；预览在 setup.py 里看授权）。
TABLE = {
    ALLOW: """/api/tasks /api/tasks/*/release /api/tasks/*/block /api/tasks/*/unblock /api/tasks/*/reject /api/tasks/*/prepare /api/tasks/*/sync
              /api/tasks/*/sync-rules /api/tasks/*/rereview /api/tasks/*/commit /api/tasks/*/done /api/auto/tasks /api/auto/tasks/*/start /api/auto/tasks/*/resume /api/auto/tasks/*/recover
              /api/auto/tasks/*/test /api/auto/on /api/auto/off /api/auto/stop /api/auto/check /api/auto/check/clean /api/hub/projects/*/start /api/hub/doctor /api/hub/attach/preview
              /api/chat/messages /api/chat/messages/*/import /api/chat/groups /api/chat/pause /api/chat/resume /api/chat/stop /api/asks""",
    "push": "/api/push", "project": "/api/chat/messages/*/create_project /api/hub/attach /api/hub/create", "limits": "/api/agents/*", "parallel": "/api/auto/parallel",
    "board": "/api/hub/restart /api/hub/stop", "sessions": "DELETE:/api/chat/groups", "records": "/api/auto/clean",
    OWNER: """/api/auth/keys /api/auth/keys/*/grant /api/auth/keys/*/revoke /api/auth/logout /api/tasks/*/clean /api/asks/*/dismiss /api/hub/work-root /api/reply-lang
              /api/connections /api/connections/*/edit /api/connections/*/key /api/connections/*/delete /api/connections/*/try /api/connections/use""",
}
RULES = [(kind, method or "POST", re.compile(path.replace("*", "[^/]+")))
         for kind, entries in TABLE.items() for method, _, path in (e.rpartition(":") for e in entries.split())]


def rule(method: str, path: str) -> str | None:
    return next((kind for kind, m, pattern in RULES if m == method and pattern.fullmatch(path)), None)


def bearer(scope) -> str | None:
    """请求头 Authorization: Bearer <密钥> 里的密钥。有这个头就只认它，不看 Cookie；别的网页带不上这个头，所以 Guard 这时不要求 Origin。"""
    kind, _, key = Headers(scope=scope).get("authorization", "").partition(" ")
    return key.strip() if kind.lower() == "bearer" else None


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


def project_id(project: Path) -> str:
    """项目路径的哈希：/api/ping 用它说明这是哪个项目的看板，不登录也能看到，所以不给路径本身。"""
    return _hash(str(Path(project).resolve()).lower())


def owner_key(data: Path) -> str:
    """读本人密钥，没有就生成。几个看板同时第一次启动时，只有一份会留下。报错里不带文件内容。"""
    path = Path(data) / "auth" / "owner.key"
    try:
        if not path.exists():
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)  # Windows 上只有本人、管理员和系统能进
            tmp = path.with_name(f"owner.{secrets.token_hex(8)}.tmp")
            tmp.write_text("nxk_" + secrets.token_urlsafe(32), encoding="ascii")
            with suppress(FileExistsError):
                os.rename(tmp, path)  # Windows 上目标已经存在时报错，不覆盖
            tmp.unlink(missing_ok=True)
        for i in range(21):  # Windows：别的看板刚把文件改成这个名字、还没放手时，读取会被拒绝，稍等重试，最后一次照常抛出
            with suppress(*[PermissionError] * (i < 20)):
                key = path.read_text(encoding="ascii").strip()
                break
            time.sleep(0.05)
    except (OSError, ValueError) as e:
        raise NexusError(f"读写不了本人密钥 {path}（{type(e).__name__}）：请检查这个目录的权限") from None
    if not KEY.fullmatch(key):
        raise NexusError(f"本人密钥 {path} 的内容不对：请删掉这个文件再重新启动，会自动生成新的")
    return key


def _sign(key: str, payload: str) -> str:
    return hmac.new(key.encode(), b"nexus-login:" + payload.encode(), hashlib.sha256).hexdigest()


def link(data: Path, port: int) -> str:
    """用本人密钥签发一个登录码，返回带登录码的链接。登录码放在 # 后面：浏览器不会把它发给服务器，由登录页读出来提交。"""
    payload = f"{time.time_ns()}.{secrets.token_urlsafe(16)}"
    return f"http://127.0.0.1:{port}{LOGIN}#nxc_{payload}.{_sign(owner_key(data), payload)}"


class Auth:
    def __init__(self, data: Path, project: Path, record=lambda action, detail: None):
        """record(事件, 说明)：把密钥和授权的变化、密钥用授权做的操作记进这个看板的任务库。"""
        self.data, self.path, self.project, self.record = Path(data), Path(data) / "auth" / "auth.db", project_id(project), record
        self.cookie = "nexus_" + project_id(data)[:8]  # Cookie 不分端口：同一个数据目录的看板共用，不同数据目录的互不覆盖
        owner_key(self.data)
        self.keys()  # 建好 auth.db，读写不了就不启动

    @contextmanager
    def _open(self, write: bool = False):
        """打开 auth.db；write 时是一个写事务，中途出错等于没做。读写出错换成中文说明，调用的地方一律当作不能访问。"""
        try:
            with closing(sqlite3.connect(self.path, timeout=5, isolation_level=None)) as conn:
                conn.execute("CREATE TABLE IF NOT EXISTS sessions (hash TEXT PRIMARY KEY, seen REAL NOT NULL)")  # 本人的登录
                conn.execute("CREATE TABLE IF NOT EXISTS used (hash TEXT PRIMARY KEY, at INTEGER NOT NULL)")  # hash 为空的那行：上次退出所有登录的时间
                conn.execute("CREATE TABLE IF NOT EXISTS keys (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE, "  # 作废后留着名字，hash 是 NULL
                             "hash TEXT UNIQUE, grants TEXT NOT NULL DEFAULT '', created TEXT NOT NULL)")
                conn.execute("CREATE TABLE IF NOT EXISTS key_sessions (hash TEXT PRIMARY KEY, seen REAL NOT NULL, key INTEGER NOT NULL)")  # 用专用密钥登录的浏览器
                if write:
                    conn.execute("BEGIN IMMEDIATE")
                yield conn
                if write:
                    conn.execute("COMMIT")
        except (sqlite3.Error, OSError) as e:
            raise NexusError(f"读写不了数据目录里的 auth/auth.db（{type(e).__name__}）：请稍后重试；一直这样就关掉看板、"
                             "删掉这个文件，再双击 start-nexus.bat（专用密钥要重新生成）") from None

    def redeem(self, code: object) -> str | None:
        """用登录码换登录状态，返回放进 Cookie 的值；登录码写错、过期、用过，或者在「退出所有登录」之前签发的，返回 None。"""
        found = CODE.fullmatch(code) if isinstance(code, str) else None
        if not found or not hmac.compare_digest(_sign(owner_key(self.data), found[1]), found[3]):
            return None
        issued, token = int(found[2]), secrets.token_urlsafe(32)
        with self._open(write=True) as conn:  # 几个看板同时收到同一个登录码时，只有一个能成功
            now = time.time_ns()  # 拿到锁以后再取时间：和「退出所有登录」分得清先后
            if not 0 <= now - issued < CODE_SEC * 10**9:
                return None
            conn.execute("DELETE FROM used WHERE at<? OR at>?", (now - CODE_SEC * 10**9, now))  # 过期的不用再记；比现在还晚的是系统时间调回过
            if conn.execute("SELECT 1 FROM used WHERE hash=? OR (hash='' AND at>=?)", (_hash(code), issued)).fetchone():
                return None
            conn.execute("INSERT INTO used VALUES (?, ?)", (_hash(code), issued))
            conn.execute("DELETE FROM sessions WHERE seen<?", (now / 10**9 - IDLE_SEC,))
            conn.execute("INSERT INTO sessions VALUES (?, ?)", (_hash(token), now / 10**9))
        return token

    def login_key(self, key: object) -> str | None:
        """浏览器用专用密钥登录，返回放进 Cookie 的值；密钥写错或已作废返回 None。"""
        token, now = secrets.token_urlsafe(32), time.time()
        with self._open(write=True) as conn:
            if not (found := conn.execute("SELECT id FROM keys WHERE hash=?", (_hash(str(key)),)).fetchone()):
                return None
            conn.execute("DELETE FROM key_sessions WHERE seen<?", (now - IDLE_SEC,))
            conn.execute("INSERT INTO key_sessions VALUES (?, ?, ?)", (_hash(token), now, found[0]))
        return token

    def who(self, token: str, key: str | None = None) -> Who | None:
        """这次请求是谁发的：有 key（请求头里的专用密钥）就只看它，没有才看 Cookie 里的 token。没登录、已过期、已作废返回 None。"""
        if not (token if key is None else key) or not self.path.exists():
            return None
        with self._open() as conn:
            if key is not None:
                row = conn.execute("SELECT id, name, grants FROM keys WHERE hash=?", (_hash(key),)).fetchone()
                return row and Who(row[0], row[1], tuple(row[2].split()))
            row = conn.execute("SELECT 0, '', '', seen FROM sessions WHERE hash=:h UNION ALL SELECT k.id, k.name, k.grants, s.seen "
                               "FROM key_sessions s JOIN keys k ON k.id=s.key AND k.hash IS NOT NULL WHERE s.hash=:h", {"h": _hash(token)}).fetchone()
            if row is None or (idle := (now := time.time()) - row[3]) > IDLE_SEC:
                return None
            if idle > RENEW_SEC and not conn.execute(f"UPDATE {'key_sessions' if row[0] else 'sessions'} SET seen=? WHERE hash=?", (now, _hash(token))).rowcount:
                return None  # 刚好被退出或作废
            return Who(row[0], row[1], tuple(row[2].split()), idle > RENEW_SEC)

    def logout_all(self) -> None:
        """退出所有登录：已有的登录状态（包括用专用密钥登录的）和还没用的登录码都作废。专用密钥本身不作废。"""
        with self._open(write=True) as conn:
            conn.execute("DELETE FROM sessions")
            conn.execute("DELETE FROM key_sessions")
            conn.execute("INSERT OR REPLACE INTO used VALUES ('', ?)", (time.time_ns(),))

    def keys(self) -> dict:
        with self._open() as conn:
            rows = conn.execute("SELECT id, name, grants, created FROM keys WHERE hash IS NOT NULL ORDER BY id").fetchall()
        return {"grants": GRANTS, "keys": [{"id": i, "name": name, "grants": grants.split(), "created": at} for i, name, grants, at in rows]}

    def create_key(self, name: object) -> dict:
        """生成专用密钥，授权全关。原文只在这里返回一次，之后只有哈希。名字不能重复，作废的也算：历史里按名字区分是谁做的。"""
        name = " ".join(name.split()) if isinstance(name, str) else ""
        if not 0 < len(name) <= 20 or not name.isprintable():
            raise NexusError("请给密钥起个名字，最多 20 个字。")
        key = "nxk_" + secrets.token_urlsafe(32)
        with self._open(write=True) as conn:
            if conn.execute("SELECT 1 FROM keys WHERE name=?", (name,)).fetchone():
                raise NexusError(f"「{name}」已经用过（作废的也算），请换一个名字，历史记录里才分得清。")
            made = conn.execute("INSERT INTO keys(name, hash, created) VALUES (?, ?, ?)", (name, _hash(key), timestamp())).lastrowid
            self.record("key_create", f"生成专用密钥「{name}」")  # 写不进任务库时抛出，这次什么都没做；下面两处也一样
        return {"id": made, "name": name, "key": key}

    def change_key(self, key_id: int, grant: str | None = None, on: object = None) -> None:
        """打开或关闭一项授权。grant 是 None 时作废这个密钥，用它登录的浏览器一起失效。"""
        if grant is not None and (grant not in GRANTS or type(on) is not bool):
            raise NexusError(f"授权只能是 {' / '.join(GRANTS)}，on 只能是 true 或 false。")
        with self._open(write=True) as conn:
            if not (row := conn.execute("SELECT name, grants FROM keys WHERE id=? AND hash IS NOT NULL", (key_id,)).fetchone()):
                raise NexusError("没有这个专用密钥，或者已经作废，请刷新页面。")
            if grant is None:
                conn.execute("UPDATE keys SET hash=NULL, grants='' WHERE id=?", (key_id,))
                conn.execute("DELETE FROM key_sessions WHERE key=?", (key_id,))
                self.record("key_revoke", f"作废专用密钥「{row[0]}」")
            elif on != (grant in (old := row[1].split())):
                conn.execute("UPDATE keys SET grants=? WHERE id=?", (" ".join([g for g in old if g != grant] + [grant] * on), key_id))
                self.record("key_grant", f"{'打开' if on else '关闭'}「{row[0]}」的授权：{GRANTS[grant]}")

    def set_cookie(self, token: str) -> str:
        return f"{self.cookie}={token}; HttpOnly; Max-Age={IDLE_SEC}; Path=/; SameSite=Strict"


def _login_page(status: int = 200) -> HTMLResponse:
    page, words = PAGE.read_text(encoding="utf-8"), {}
    with suppress(OSError, ValueError):  # 登录页用得到的英文（T-150）直接写进页面；读不到时显示中文
        words = json.loads(PAGE.with_name("en.json").read_text(encoding="utf-8"))
    used = json.dumps({zh: en for zh, en in words.items() if zh in page}, ensure_ascii=False).replace("<", "\\u003c")
    return HTMLResponse(page.replace("const EN = {};", f"const EN = {used};", 1), status, {**NO_STORE, "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY"})


class Gate:
    """ASGI 中间件：没登录的请求到不了路由（浏览器打开页面时给登录页，其他请求给 JSON，都是 401），专用密钥没有授权的操作也到不了（403）。"""

    def __init__(self, app, auth: Auth):
        self.app, self.auth = app, auth

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] == "lifespan" or (scope["type"] == "http" and scope["path"] in OPEN):
            return await self.app(scope, receive, send)
        if scope["type"] != "http":  # 看板没有 WebSocket
            return await send({"type": "websocket.close"})
        token, key, kind = HTTPConnection(scope).cookies.get(self.auth.cookie, ""), bearer(scope), None
        try:
            who = await asyncio.to_thread(self.auth.who, token, key)
        except NexusError as e:
            return await JSONResponse({"error": str(e)}, 503, NO_STORE)(scope, receive, send)
        if who is None:
            page = scope["method"] == "GET" and "text/html" in Headers(scope=scope).get("accept", "").lower()
            return await (_login_page(401) if page else JSONResponse({"error": EXPIRED if key is None else BAD_KEY}, 401, NO_STORE))(scope, receive, send)
        VIA.set(who if who.id else None)  # 接口在线程里运行时也看得到；外层的 asks.Watch 在回应时也要看
        if who.id and scope["method"] not in ("GET", "HEAD") and not scope["path"].startswith("/p/"):  # /p/ 由总入口转发给子看板，在那边再判断
            kind = rule(scope["method"], scope["path"])
            if kind != ALLOW and kind not in who.grants:
                why = f"「{GRANTS[kind]}」需要本人授权，请让本人在设置页给「{who.name}」打开" if kind in GRANTS else "这个操作只有本人能做"
                return await JSONResponse({"error": f"{why}。什么都没做。"}, 403, NO_STORE)(scope, receive, send)
        over, checked = False, time.monotonic()

        async def out(message) -> None:  # 事件流会一直开着：发送时隔一会儿重新核对，退出所有登录、作废密钥以后就断开
            nonlocal over, checked
            if who.renew and message["type"] == "http.response.start":
                message = {**message, "headers": [*message.get("headers", ()), (b"set-cookie", self.auth.set_cookie(token).encode())]}
            if kind in GRANTS and kind != "limits" and message["type"] == "http.response.start" and message["status"] < 400:  # 改限流自己会记一条
                with suppress(NexusError):  # 已经做完了，没记下也照常回应；原因由 db.log 写到标准错误
                    await asyncio.to_thread(self.auth.record, "key_use", GRANTS[kind])
            if not over and message.get("more_body") and time.monotonic() - checked >= STREAM_SEC:
                checked = time.monotonic()
                try:
                    over = await asyncio.to_thread(self.auth.who, token, key) is None
                except NexusError:
                    over = True
                if over:
                    await send({"type": "http.response.body", "body": b"", "more_body": False})
            if not over:
                await send(message)

        async def incoming():
            return {"type": "http.disconnect"} if over else await receive()

        await self.app(scope, incoming, out)


def mount(app: FastAPI, data: Path, project: Path, record) -> Auth:
    """在 chat_routes.mount 和 asks.mount 之后调用：Gate 排在 Guard 和 Watch 里面，Host、Origin 不对的先被 Guard 拒绝。"""
    auth = app.state.auth = Auth(data, project, record)
    app.user_middleware.append(Middleware(Gate, auth=auth))
    app.get(PING)(lambda: {"nexus": True, "project": auth.project})
    app.get(LOGIN)(lambda: _login_page())
    app.post("/api/auth/logout")(lambda: auth.logout_all() or {"ok": True})
    @app.post(LOGIN)
    async def login(request: Request) -> Response:
        body = {}
        if int(request.headers.get("content-length") or 0) <= 1024:  # 还没登录：只读很小的请求体。自己解析，出错时不会把内容写进回应
            with suppress(ValueError):
                body = await request.json()
        body, status = body if isinstance(body, dict) else {}, 401
        use, value, problem = (auth.login_key, body["key"], BAD_KEY) if "key" in body else (auth.redeem, body.get("code"), BAD_CODE)
        try:
            if token := await asyncio.to_thread(use, value):
                return JSONResponse({"ok": True}, headers={**NO_STORE, "Set-Cookie": auth.set_cookie(token)})
        except NexusError as e:
            problem, status = str(e), 400
        return JSONResponse({"error": problem}, status, {**NO_STORE, "X-English": json.dumps(translate(problem))})  # 登录页读不到 en.json，英文放在回应头里（T-152）
    return auth
