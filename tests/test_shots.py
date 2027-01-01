"""页面自动截图：改了 nexus/static/ 就用本机的 Edge 或 Chrome 截下七个页面、两个任务目录、三个同步、首次使用向导四步，以及所有页面的英文界面，图片写到 runtime/shots/，供人对照。

- 不启动看板，不读任务库和数据目录：测试在 127.0.0.1 的随机端口起一个临时服务，返回页面和 tests/shots/data.py 里的示例数据。
- 临时服务同时是浏览器的代理（包括本机地址），浏览器发出的所有请求都只到它这里，别的地址一律拒绝，所以不能联网；页面地址因此可以固定，
  页面上显示的端口不随机，同样的代码每次截出来一样。
- 每个画面一条测试，各用各的服务、浏览器和临时用户目录，可以并行。任务最多收 24 张，APART 里的画面写到 runtime/shots-more/，检查一样，只是不收。
- nexus/static/ 相对 HEAD 没有改动时跳过，NEXUS_SHOTS=1 强制运行；找不到浏览器或浏览器启动不了时跳过。"""

from __future__ import annotations

import contextlib
import functools
import http.client
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest

from nexus import api, auth, config as nx_config, db as nx, doctor, hub, shots, web, worktree
from nexus.auto import usage
from nexus.chat import agents
from nexus.gitops import Git

from .conftest import board, commit_all, git
from .fake_tests import png
from .shots import data
from .test_auto import TEMPLATES, project, wait_until  # noqa: F401
from .test_checks import enable_tests
from .test_hub import alive, project as hub_project, register
from .test_prepare import ON, put_flow

ROOT = Path(__file__).resolve().parents[1]
STATIC, OUT = ROOT / "nexus" / "static", ROOT / "runtime" / "shots"
INJECT = (Path(__file__).parent / "shots" / "inject.js").read_text(encoding="utf-8")
ADDRESS = "127.0.0.1:8700"  # 页面看到的地址；真正的端口是随机的，请求都经代理到临时服务，不会连到这个端口
BASES = ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA")
EXES = (Path("Microsoft/Edge/Application/msedge.exe"), Path("Google/Chrome/Application/chrome.exe"))
SETTLE, BUDGET, TIMEOUT = 3000, 6000, 90  # 页面加载后多久收集事实、多久截图（毫秒，浏览器的虚拟时间）；浏览器最多运行多久（秒）

# 页面 → (地址里的 hash, 主区和右栏里必须出现的文字)
PAGES = {
    "workbench": ("", ["超时的原因现在散在三个地方", "待你处理", "商品页支持批量改价", "示例助手 请求「推送」", "去处理", "忽略"]),
    "tasks": ("#tasks", [data.LONG_TITLE, "群聊里的图片可以放大查看", "调研：Windows 服务方式运行看板"]),
    "review": ("#review/T-104", [data.LONG_TITLE, "RelayLineTimeoutSummaryPanel.html", "等待时间从进入当前阶段算起"]),
    "git": ("#git", ["git@github.com:demo-team/nexus.git", data.SUBJECTS[0]]),
    "security": ("#security", [".nexus/CONFIRMED.md", "有未提交改动"]),
    "projects": ("#projects", ["shop", "看板子进程已退出", "python -m nexus.tools.attach"]),
    "settings": ("#settings", ["环境检查", "开始检查", data.DOCTOR["result"]["text"], "颜色主题", "允许的工作根目录", "没有启用：任务都在主目录里做", data.KEYS["keys"][0]["name"], "代做人工验收", "添加 API 接入", "密钥 …x9Yz"]),
    # 启用了任务目录的两组示例（T-109，data.VARIANTS）：正在任务目录里做；已提交未合并。两组都有可以准备的和待清理的
    "taskdir": ("#tasks", ["准备工作目录", f"任务目录：{data.task_dir('T-109')['path']}（分支 task/T-109）", data.CLEAN["merge"]["text"], "重试清理"]),
    "merging": ("", [f"任务目录：{data.task_dir('T-104')['path']}（分支 task/T-104）", data.COMMITTED["merge"]["text"], "领取前要先准备工作目录"]),
    # 同步目标分支的三种状态（T-114）：可以同步规则、提交并同步要人选择、有冲突
    "syncrules": ("#tasks", ["main 有 3 个新提交，这个任务里还没有", data.LONG_RULE, "同步规则"]),
    "choice": ("", ["提交并同步 T-104", "要由你选择同步以后要不要重新评审", ".nexus/CONFIRMED.md", "和本任务无关", "重新评审"]),
    "conflict": ("", ["和 main 的新提交有冲突", *data.CLASH, f"进入任务目录 {data.task_dir('T-104')['path']}", f"git merge {data.HEAD[:12]}", "回到这里点「重新评审」",
                      "main 比这些待领取的任务新", "同步规则"]),
    # 首次使用向导的四步（T-147，data.GUIDES）
    "guide-check": ("#guide/1", ["首次使用向导", "重新检查", "能用的不够两家", "codex login", "环境检查通过以后才能继续"]),
    "guide-add": ("#guide/2", ["新建项目", "目录要是空的，没有就新建", "已停止", "未接入", "项目「运行中」以后才能继续"]),
    "guide-trust": ("#guide/3", [f"Set-Location -LiteralPath '{data.LONG_MAIN}'; claude", f"Set-Location -LiteralPath '{data.LONG_MAIN}'; codex", "我已完成"]),
    "guide-first": ("#guide/4", ["给 README 加一行说明", "用会员登录的会用掉会员额度，用 API 接入的按 API 计费", "打开填好的任务", "还没有任务"]),
    # 英文界面（T-150）：名称以 -en 结尾的用英文，其余固定用中文。任务标题、群聊消息、密钥名称这些原样显示，后台给的操作名和原因翻译（T-152）
    "workbench-en": ("", ["超时的原因现在散在三个地方", "For you", "商品页支持批量改价", "示例助手 asks for “Push”", "No permission for “Push”", "Open", "Dismiss"]),
    "tasks-en": ("#tasks", [data.LONG_TITLE, "Spec (what to do + done when)", "Bug fix", "Start automatically", "Create task"]),
    "login-en": ("login", ["Sign in to RelayTern", "Sign in with an access key"]),
    # 其余页面的英文界面（T-151），示例数据和中文画面一样（data.sample_name）；chat 是独立打开的群聊页
    "review-en": ("#review/T-104", [data.LONG_TITLE, "Files you reviewed: 0 / 5", "Mark as reviewed, go to next"]),
    "git-en": ("#git", [data.SUBJECTS[0], "Workspace", "To push: 2", "Already in origin/main"]),
    "security-en": ("#security", [".nexus/CONFIRMED.md", "Protected paths", "Fixed rules (always on)"]),
    "projects-en": ("#projects", ["shop", "Add project", "Show log (last 2 lines)"]),
    "settings-en": ("#settings", ["Environment check", "Start check", "Color theme", "Allowed root folder", "Off: all tasks are done in the main folder", data.KEYS["keys"][0]["name"], "Add API connection", "key …x9Yz"]),
    "guidecheck-en": ("#guide/1", ["First-time guide", "Check again", "Fewer than two tools work", "codex login", "You can go on after the environment check passes"]),
    "guideadd-en": ("#guide/2", ["New project", "The folder must be empty", "You can go on when the project says “Running”"]),
    "guidetrust-en": ("#guide/3", [f"Set-Location -LiteralPath '{data.LONG_MAIN}'; claude", "I have done this"]),
    "guidefirst-en": ("#guide/4", ["Open the filled-in task", "No tasks yet"]),
    "chat-en": ("chat", ["超时的原因现在散在三个地方", "Main chat #main · read-only", "Preview and import", "Usage in this chat (today)", "About this chat"]),
}
BOTTOM = {"taskdir": "#task-view"}  # 截图前滚到底的区域：1280 那张图比窗口高一点，待清理的在最下面
VIEW = {"conflict": "重新评审"}  # 截图前滚到看得见这个按钮：1280 那张图的右栏放不下全部处理步骤
# 截图前依次点的按钮：打开确认框；再点一次确认，示例数据回应有冲突。向导的第 2 步打开表单，选「新建项目」
PRESS = {"choice": ["提交并同步"], "conflict": ["提交并同步", "提交并同步"], "guide-add": ["添加项目", "新建项目"], "tasks-en": ["+ New task"], "guideadd-en": ["Add project", "New project"]}
VISIBLE = {  # 图片里真正要看得到的文字（滚出去的不算）：任务目录的四种状态，同步的三种状态
    "taskdir": ["准备工作目录", f"任务目录：{data.task_dir('T-109')['path']}", data.CLEAN["merge"]["text"]],
    "merging": [data.COMMITTED["merge"]["text"]],
    "syncrules": ["同步规则", f"改过的规则文件：{data.LONG_RULE}"],
    "choice": ["要由你选择同步以后要不要重新评审", "SPEC.md", "和本任务无关", "重新评审", "提交并同步"],
    "conflict": [*data.CLASH, f"git merge {data.HEAD[:12]}", "回到这里点「重新评审」", "重新评审"],
}
SIZES = [(2560, 1300), (1280, 800)]
ONLY_1280 = {"choice"}  # 确认框的宽度固定，两种屏宽看起来一样
# 最多收 24 张：这几个画面照样截、照样检查，图片写到 runtime/shots-more/，不收进任务，名额留给向导（T-147）和英文界面（T-150）；其余页面的英文界面（T-151）也放在这里
APART = {"taskdir", "merging", "syncrules", "conflict", "git", "security", "projects"} | {page for page in PAGES if page.endswith("-en")} - {"workbench-en", "tasks-en", "login-en"}
SHOTS = [(page, "dark", size) for page in PAGES for size in SIZES if size == SIZES[1] or page not in ONLY_1280] + [("workbench", "light", SIZES[0])]
needs_browser = pytest.mark.host  # 要启动真实的 Edge 或 Chrome，沙箱里启动不了，只会跳过


def shot_name(page: str, theme: str, size: tuple[int, int]) -> str:
    return f"{page}{'' if theme == 'dark' else '-' + theme}-{size[0]}"


# ---------- 要不要运行、用哪个浏览器 ----------


@functools.cache
def static_changed() -> bool:
    """nexus/static/ 相对 HEAD 有没有改动，含未跟踪的文件。git 查不了时当作有改动，照常截图。"""
    p = subprocess.run(["git", "--no-optional-locks", "status", "--porcelain", "--untracked-files=all", "--", "nexus/static"], cwd=ROOT,
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
    return p.returncode != 0 or bool(p.stdout.strip())


def find_browser() -> Path | None:
    """只看 BASES 下的固定安装路径，不搜 PATH 和当前目录；变量是空的或相对路径时跳过，落在项目目录或当前目录里的也不用。"""
    roots = [ROOT, Path.cwd().resolve()]
    for exe in EXES:
        for base in filter(None, map(os.environ.get, BASES)):
            path = Path(base) / exe
            if path.is_absolute() and path.is_file() and not any(path.resolve().is_relative_to(r) for r in roots):
                return path
    return None


@pytest.fixture
def browser() -> Path:
    return find_browser() or pytest.skip(f"找不到 Edge 或 Chrome：只查 {'、'.join(BASES)} 下的固定安装路径")


# ---------- 临时服务 ----------


class Site(ThreadingHTTPServer):
    """一个画面用的临时服务，也是浏览器的代理：只回答 ADDRESS 的请求。extra 是测试故意加进看板页面的 HTML。"""
    daemon_threads = True
    request_queue_size = 128  # 默认只排 5 个连接：页面一次发七八个请求，多出来的会被拒绝，画面上就偶尔少一块

    def __init__(self, theme: str, extra: str = "", name: str = ""):
        super().__init__(("127.0.0.1", 0), Handler)
        self.name = name  # 画面的名称，示例数据按它换（data.VARIANTS、data.GUIDES）
        self.extra, self.opened, self.missing, self.report = extra, False, [], None
        storage = {"nexus:theme": theme, "nexus:lang": "en" if name.endswith("-en") else "zh"} | {f"nexus:v5:{data.STATE['project_name']}:tasks-{group}": "true" for group in ("flight", "todo", "blocked", "done")} | data.STORAGE.get(data.sample_name(name), {})
        cfg = {"now": int(data.NOW.timestamp() * 1000), "settle": SETTLE, "storage": storage, "bottom": BOTTOM.get(name), "view": VIEW.get(name), "press": PRESS.get(name, [])}  # storage：主题，语言（不跟浏览器走），任务页的分组都展开
        self.inject = "<script>" + INJECT.replace("__CFG__", json.dumps(cfg)) + "</script>"

    def page(self, name: str) -> bytes:
        html = auth._login_page().body.decode("utf-8") if name == "login.html" else (STATIC / name).read_text(encoding="utf-8")  # 登录页的英文由后台填进去
        parts = re.split(r"(?m)^<head>$", html)  # 只认单独成行的开始标签：脚本注释里也会提到 <head>
        assert len(parts) == 2, f"{name} 里没有唯一的 <head>，注入脚本放不进去"
        return ("<head>" + self.inject + (self.extra if name == "v5.html" else "")).join(parts).encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    server: Site
    protocol_version = "HTTP/1.1"  # 读完状态后还要读任务详情等，复用连接，减少并行截图时的短连接
    disable_nagle_algorithm = True  # 响应头和正文分两次写，不等前一次的确认再发正文

    def log_message(self, *args) -> None:
        pass

    def reply(self, status: int, body: bytes = b"", kind: str = "application/json; charset=utf-8") -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def ours(self) -> bool:
        """不是页面地址的请求（浏览器自己的后台请求，或者页面引用了外部地址）：拒绝，不转发。"""
        if urlsplit(self.path).netloc == ADDRESS:
            return True
        self.reply(403)
        return False

    def do_CONNECT(self) -> None:
        # 浏览器收到拒绝就可能断开，不再跟写一份 HTML 错误页。
        self.send_response(403)
        self.send_header("Connection", "close")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        if not self.ours():
            return
        url = urlsplit(self.path)
        if name := {"/": "v5.html", "/chat": "chat.html", "/login": "login.html"}.get(url.path):
            self.server.opened = True
            return self.reply(200, self.server.page(name), "text/html; charset=utf-8")
        if url.path == "/en.json":
            return self.reply(200, (STATIC / "en.json").read_bytes())
        if self.server.extra and (old := re.fullmatch(r"/api/tasks/T-(103|104)/shots/[a-z]+-1280\.png", url.path)):  # 只在故意展开画面对比时提供
            return self.reply(200, png(shape=(1280, 800), gray=60 if old[1] == "103" else 120), "image/png")
        if (found := data.respond(url.path, dict(parse_qsl(url.query)), self.server.name)) is None:
            self.server.missing.append(f"GET {url.path}")
            return self.reply(404, b"{}")
        self.reply(200, json.dumps(found, ensure_ascii=False).encode("utf-8"))

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if not self.ours():
            return
        if (path := urlsplit(self.path).path) == "/__shots/report":
            self.server.report = json.loads(body)
            return self.reply(200, b"{}")
        if (found := data.POSTS.get(self.server.name, {}).get(path)) is not None:  # 只有截图前要点的那几个按钮会发
            return self.reply(200, json.dumps(found, ensure_ascii=False).encode("utf-8"))
        self.server.missing.append(f"POST {path}")  # 打开页面不应该改任何东西
        self.reply(405, b"{}")

    do_PUT = do_PATCH = do_DELETE = do_POST


# ---------- 截图和检查 ----------


@dataclass
class Shot:
    image: Path
    size: tuple[int, int]
    theme: str
    report: dict | None
    missing: list[str] = field(default_factory=list)
    log: str = ""  # 浏览器的退出情况和输出，出错时给人看


def shoot(exe: Path, image: Path, page: str, theme: str, size: tuple[int, int], extra: str = "") -> Shot:
    image.parent.mkdir(parents=True, exist_ok=True)
    image.unlink(missing_ok=True)  # 截图失败时不留下上一次的图
    profile = Path(tempfile.mkdtemp(prefix="nexus-shots-"))
    try:
        with Site(theme, extra, page) as site:
            threading.Thread(target=site.serve_forever, daemon=True).start()
            try:
                log = run_browser(browser_args(exe, image, profile, site.server_port, page, size))
            finally:
                site.shutdown()
    finally:
        remove(profile)
    if not site.opened:
        pytest.skip(f"浏览器启动不了（{exe}）：{log}")
    return Shot(image, size, theme, site.report, site.missing, log)


def browser_args(exe: Path, image: Path, profile: Path, port: int, page: str, size: tuple[int, int]) -> list[str]:
    return [
        str(exe), "--headless=new", "--disable-gpu", "--force-device-scale-factor=1", "--force-prefers-reduced-motion", "--no-first-run",
        "--disable-partial-raster",  # 尝试减少调整窗口后群聊输入框圆角的抗锯齿色差
        "--no-default-browser-check", "--disable-extensions", "--disable-sync", "--disable-background-networking", "--disable-component-update",
        "--disable-default-apps", f"--user-data-dir={profile}", f"--proxy-server=http://127.0.0.1:{port}",
        "--proxy-bypass-list=<-loopback>", "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1",  # 本机地址也走代理；别的名字解析不了
        f"--window-size={size[0]},{size[1]}", f"--virtual-time-budget={BUDGET}", f"--screenshot={image}", f"http://{ADDRESS}/{PAGES[page][0]}"]


def run_browser(argv: list[str]) -> str:
    """运行到浏览器自己退出或超时，返回退出情况。整个进程树在 Job Object 里（和调起 CLI 相同），返回前全部结束。"""
    try:
        tree = agents.Tree(argv, Path(tempfile.gettempdir()), subprocess.DEVNULL, False)
    except (OSError, agents.CliError) as e:
        return str(e)
    try:
        out, err = agents._communicate(tree, None, TIMEOUT)
        return f"退出码 {tree.proc.returncode}，输出：{(out + err).decode('utf-8', 'replace').strip()[-600:] or '（无）'}"
    except subprocess.TimeoutExpired:
        return f"超过 {TIMEOUT} 秒没有结束"
    finally:
        tree.close()
        tree.proc.wait(10)
        for pipe in (tree.proc.stdout, tree.proc.stderr):
            pipe.close()


def remove(folder: Path) -> None:
    """删掉临时用户目录。Windows 上还有浏览器进程占着就删不掉，所以删成功也说明没有残留进程。"""
    deadline = time.monotonic() + 15
    while folder.exists():
        shutil.rmtree(folder, ignore_errors=time.monotonic() < deadline)  # 到时间还删不掉就抛出原因
        time.sleep(0.1)


def png_size(path: Path) -> tuple[int, int] | None:
    raw = path.read_bytes()[:24] if path.is_file() else b""
    return struct.unpack(">II", raw[16:24]) if raw[:8] == b"\x89PNG\r\n\x1a\n" and len(raw) == 24 else None


def problems(shot: Shot, texts: list[str]) -> list[str]:
    """这个画面不符合的地方，没有就是空列表。"""
    r = shot.report
    if r is None:
        return [f"页面没有交回检查结果（{shot.log}）"]
    found = [] if (got := png_size(shot.image)) == shot.size else [f"图片尺寸应为 {shot.size}，实际 {got}（{shot.log}）"]
    if (r["width"], r["height"]) != shot.size:
        found.append(f"页面可见区域应为 {shot.size}，实际 {(r['width'], r['height'])}")
    if r["theme"] != shot.theme:
        found.append(f"主题应为 {shot.theme}，实际 {r['theme']}")
    found += [f"有横向滚动条：{x}" for x in r["overflow"]] + [f"脚本报错：{x}" for x in r["errors"]]
    found += [f"按钮重叠：{x}" for x in r["overlap"]]
    found += [f"页面请求了没有示例数据的地址：{x}" for x in dict.fromkeys(shot.missing)]
    if len(r["mains"]) != 1:
        found.append(f"应该正好显示一个主区，实际 {r['mains']}")
    text = re.sub(r"\s+", " ", r["text"])
    return found + [f"主区和右栏里没有「{t}」" for t in texts if re.sub(r"\s+", " ", t) not in text]


@needs_browser
@pytest.mark.parametrize("page, theme, size", SHOTS, ids=[shot_name(*s) for s in SHOTS])
def test_page_shot(page, theme, size, request):
    if os.environ.get("NEXUS_SHOTS") != "1" and not static_changed():
        pytest.skip("nexus/static/ 相对 HEAD 没有改动；要截图就设环境变量 NEXUS_SHOTS=1")
    name = shot_name(page, theme, size)
    shot = shoot(request.getfixturevalue("browser"), (OUT.with_name("shots-more") if page in APART else OUT) / f"{name}.png", page, theme, size)
    bad = problems(shot, PAGES[page][1])
    if shot.report:
        bad += [f"图片里看不到「{t}」" for t in VISIBLE.get(page, []) if t not in shot.report["seen"]]
        bad += ["两个选项里有预先选中的"] if shot.report["checked"] else []
        if page.endswith("-en"):  # 英文比中文长：顶栏不能挤在一起，按钮和标签上的字要写得下
            bad += [f"挤在一起或被截断：{x}" for x in shot.report["crowded"]] + ([] if shot.report["lang"] == "en" else ["界面不是英文"])
        if page == "login-en":  # 登录页没有主题设置，跟系统走
            bad = [p for p in bad if not p.startswith("主题应为")]
    if page in ONLY_1280:  # 弹窗开着时，浏览器偶尔来不及在调整窗口之后再上报一次：不看上报的尺寸，图片本身的尺寸照样看
        bad = [p for p in bad if not p.startswith("页面可见区域应为")]
    if bad:
        pytest.fail(f"画面 {name} 不符合要求（图片 {shot.image}）：\n- " + "\n- ".join(bad), pytrace=False)


# ---------- 检查本身有效（没有浏览器时跳过） ----------


@needs_browser
@pytest.mark.parametrize("extra, expect", [
    ('<style>#task-groups::after { content: ""; display: block; width: 6000px; height: 1px; }</style>', "有横向滚动条：#task-view"),
    ("<style>body { min-width: 3000px; }</style>", "有横向滚动条：整页"),
    ("<style>.task-card .actions .btn { margin-right: -60px; }</style>", "按钮重叠：「"),
    ("<script>throw new Error('故意报错')</script>", "脚本报错：/：Uncaught Error: 故意报错"),
    ("<script>Promise.reject(new Error('故意拒绝'))</script>", "脚本报错：/：未处理的 Promise 错误：故意拒绝"),
    ("<script>fetch('/api/no-such')</script>", "脚本报错：/：请求失败 /api/no-such（HTTP 404）"),
], ids=["overflow-main", "overflow-page", "overlap", "script-error", "promise", "request"])
def test_broken_page_fails_the_check(browser, tmp_path, extra, expect):
    shot = shoot(browser, tmp_path / "broken.png", "tasks", "dark", SIZES[1], extra)
    assert any(p.startswith(expect) for p in problems(shot, PAGES["tasks"][1])), problems(shot, PAGES["tasks"][1])


COMPARE = """<script>addEventListener("load", () => setTimeout(() => {  // 页面读完数据后展开画面对比，再按需要放大；没有达到预期就抛错
  const box = document.getElementById("review-shots");
  box.open = true;
  setTimeout(() => {
    const images = Array.from(box.querySelectorAll("img"));
    if (images.filter((img) => img.naturalWidth === 1280).length !== 3) throw Error("应该只读了有变化的两张和没有旧图的一张");
    ZOOM
  }, 800);
}, 1000));</script>"""
ZOOM = """images[0].closest("button").click();
    if (!document.getElementById("shot-dialog").open) throw Error("没有放大");"""


@needs_browser
@pytest.mark.parametrize("size, zoom", [(SIZES[0], ""), (SIZES[1], ""), (SIZES[1], ZOOM)], ids=["open-2560", "open-1280", "zoom-1280"])
def test_shot_compare_in_browser(browser, tmp_path, size, zoom):
    """审查页的画面对比（T-089）：展开、放大时图片读得到、不横向溢出；没展开的图片不下载。"""
    shot = shoot(browser, tmp_path / "compare.png", "review", "dark", size, COMPARE.replace("ZOOM", zoom))
    bad = problems(shot, ["1 个有变化，1 个没有旧图，1 个没有变化", "改动前是 T-103 完成时的画面", "改动后（T-104）"])
    assert [p for p in bad if not p.startswith("页面可见区域应为")] == []  # 弹窗开着时，浏览器偶尔来不及在调整窗口之后再上报一次；这里不看尺寸


@pytest.fixture
def temp(tmp_path, monkeypatch) -> Path:
    """系统临时目录换成一个空目录，用来看有没有留下东西。"""
    path = tmp_path / "temp"
    path.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(path))
    return path


def pixels(raw: bytes) -> tuple[int, list[bytes]]:
    """PNG → 每个像素几个字节、每一行的像素。只认 8 位、不交错的灰度、RGB 和 RGBA，浏览器截的都是。"""
    pos, body = 8, b""
    while pos < len(raw):
        size, kind = struct.unpack(">I4s", raw[pos:pos + 8])
        if kind == b"IHDR":
            width, height, depth, color, _, _, lace = struct.unpack(">IIBBBBB", raw[pos + 8:pos + 21])
            assert (depth, lace) == (8, 0) and color in (0, 2, 6)
        elif kind == b"IDAT":
            body += raw[pos + 8:pos + 8 + size]
        pos += size + 12
    data, step = zlib.decompress(body), {0: 1, 2: 3, 6: 4}[color]
    stride, rows = width * step, [bytes(width * step)]
    for y in range(height):
        start, up = y * (stride + 1), rows[-1]
        how, row = data[start], bytearray(data[start + 1:start + 1 + stride])
        for i in range(stride if how else 0):
            a, b, c = (row[i - step], up[i], up[i - step]) if i >= step else (0, up[i], 0)
            near = min((abs(b - c), 0, a), (abs(a - c), 1, b), (abs(a + b - 2 * c), 2, c))[2] if how == 4 else 0
            row[i] = (row[i] + (0, a, b, (a + b) // 2, near)[how]) & 255
        rows.append(bytes(row))
    return step, rows[1:]


def areas(one: bytes, two: bytes) -> list[str]:
    """两张图哪里的像素不同：连着的几行算一块，写出左右和上下的范围。像素都相同时是空列表。"""
    (step, a), (other, b) = pixels(one), pixels(two)
    if (step, len(a), len(a[0])) != (other, len(b), len(b[0])):
        return ["尺寸或颜色格式不同"]
    found: list[list[int]] = []  # [左, 右, 上, 下]
    for y, (p, q) in enumerate(zip(a, b)):
        if p == q:
            continue
        xs = [i // step for i in range(len(p)) if p[i] != q[i]]
        if found and found[-1][3] == y - 1:
            found[-1] = [min(found[-1][0], xs[0]), max(found[-1][1], xs[-1]), found[-1][2], y]
        else:
            found.append([xs[0], xs[-1], y, y])
    return [f"x {left}–{right}，y {top}–{bottom}" for left, right, top, bottom in found]


def unlike(one: Shot, two: Shot, keep: Path) -> str:
    """同一个画面两次截图不同时的说明：哪里不同，页面上报的事实有没有不同。只说字节不同查不出原因（T-153），所以两张图也留在 keep。"""
    keep.mkdir(parents=True, exist_ok=True)
    kept = [Path(shutil.copyfile(shot.image, keep / f"same-{i}.png")) for i, shot in enumerate((one, two), 1)]
    where = areas(*(path.read_bytes() for path in kept)) or ["像素都相同，只是文件内容不同"]
    a, b = one.report or {}, two.report or {}
    facts = [f"{key}：{str(a.get(key))[:300]} ≠ {str(b.get(key))[:300]}" for key in sorted({*a, *b}) if a.get(key) != b.get(key)] or ["都相同"]
    return (f"同一个画面两次截图不一样，图片在 {kept[0]} 和 {kept[1]}\n像素不同的地方（共 {len(where)} 块）：\n- " + "\n- ".join(where[:12])
            + "\n页面上报的事实：\n- " + "\n- ".join(facts))


@needs_browser
def test_same_page_gives_same_image_and_leaves_nothing(browser, tmp_path, temp, monkeypatch):
    trees, real = [], agents.Tree  # 留住 Tree（进程句柄）：句柄释放后 Windows 会把进程号分给别的进程，并行跑测试时会误判成没退出
    monkeypatch.setattr(agents, "Tree", lambda *a: (tree := real(*a), trees.append(tree))[0])
    pair = [shoot(browser, tmp_path / f"{i}.png", "workbench", "dark", SIZES[1]) for i in range(2)]
    if pair[0].image.read_bytes() != pair[1].image.read_bytes():
        pytest.fail(unlike(*pair, OUT.with_name("shots-more")), pytrace=False)
    assert len(trees) == 2 and not any(alive(tree.proc.pid) for tree in trees) and list(temp.iterdir()) == []


# ---------- 不依赖浏览器 ----------


def drawn(rows: list[bytes], step: int) -> bytes:
    """把像素写成 PNG，五种行过滤轮着用，和浏览器写的一样要还原。"""
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    def paeth(a: int, b: int, c: int) -> int:
        far = [abs(a + b - c - x) for x in (a, b, c)]
        return (a, b, c)[far.index(min(far))]

    body, up = b"", bytes(len(rows[0]))
    for y, row in enumerate(rows):
        left, corner = bytes(step) + row, bytes(step) + up
        guess = (lambda i: 0, lambda i: left[i], lambda i: up[i], lambda i: (left[i] + up[i]) // 2, lambda i: paeth(left[i], up[i], corner[i]))[y % 5]
        body += bytes([y % 5]) + bytes((row[i] - guess(i)) & 255 for i in range(len(row)))
        up = row
    head = struct.pack(">IIBBBBB", len(rows[0]) // step, len(rows), 8, {1: 0, 3: 2, 4: 6}[step], 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", head) + chunk(b"IDAT", zlib.compress(body)) + chunk(b"IEND", b"")


@pytest.mark.parametrize("step", [1, 3, 4])
def test_different_shots_say_where(tmp_path, step):
    rows = [bytes((x * 37 + y * 91 + x * y) & 255 for x in range(20 * step)) for y in range(15)]
    other = [bytearray(row) for row in rows]
    for x, y in ((4, 2), (9, 3), (7, 11)):  # 前两个在相邻的两行，算一块
        other[y][x * step] ^= 255
    one, two = drawn(rows, step), drawn([bytes(row) for row in other], step)
    assert pixels(one) == (step, rows) and areas(one, one) == []
    assert areas(one, two) == ["x 4–9，y 2–3", "x 7–7，y 11–11"]
    assert areas(one, png(shape=(3, 3))) == ["尺寸或颜色格式不同"]
    shot = []
    for i, (raw, seen) in enumerate(((one, "继续"), (two, ""))):
        (tmp_path / f"{i}.png").write_bytes(raw)
        shot.append(Shot(tmp_path / f"{i}.png", (20, 15), "dark", {"seen": seen, "width": 20}))
    said = unlike(*shot, tmp_path / "keep")
    assert "（共 2 块）：\n- x 4–9，y 2–3\n- x 7–7，y 11–11\n" in said and said.endswith("页面上报的事实：\n- seen：继续 ≠ ")
    assert [(tmp_path / "keep" / f"same-{i}.png").read_bytes() for i in (1, 2)] == [one, two]
    shot[1].report = None  # 第二次没有交回结果也写得出来
    assert "width：20 ≠ None" in unlike(*shot, tmp_path / "keep")


@contextlib.contextmanager
def through_proxy(site: Site):
    with site:
        threading.Thread(target=site.serve_forever, daemon=True).start()
        try:
            with contextlib.closing(http.client.HTTPConnection("127.0.0.1", site.server_port, timeout=10)) as proxy:
                yield proxy
        finally:
            site.shutdown()


def test_shot_proxy_reuses_connection_for_task_detail():
    with through_proxy(Site("dark", name="review")) as proxy:
        proxy.request("GET", f"http://{ADDRESS}/api/state")
        connection = proxy.sock
        key = json.load(proxy.getresponse())["in_flight"]["key"]
        proxy.request("GET", f"http://{ADDRESS}/api/tasks/{key}?packet=0")
        assert json.load(proxy.getresponse()) == data.DETAIL
        assert proxy.sock is connection
        proxy.request("CONNECT", "example.invalid:443")
        refused = proxy.getresponse()
        assert refused.status == 403 and refused.read() == b"" and refused.will_close


@pytest.mark.parametrize("path, name", [("/", "workbench-en"), ("/chat", "workbench-en"), ("/chat", "chat-en"), ("/login", "login-en")])
def test_every_page_is_served_with_the_script_once(path, name):
    """和浏览器一样经代理读页面：读得到，注入脚本只有一份，而且就在真正的 <head> 后面，先于页面自己的内容。"""
    site = Site("dark", "<i>extra</i>", name)
    with through_proxy(site) as proxy:
        proxy.request("GET", f"http://{ADDRESS}{path}")  # 代理收到的是完整地址
        html = proxy.getresponse().read().decode("utf-8")
    before, after = html.split(site.inject)  # 正好一份
    assert before.endswith("\n<head>") and "<script" not in before
    assert after.removeprefix("<i>extra</i>").startswith("\n<meta charset") and ("<i>extra</i>" in after) == (path == "/")
    if path == "/login":
        assert "Sign in to RelayTern" in after


def test_browser_that_exits_at_once_is_skipped_with_reason(tmp_path, temp):
    """用 Python 冒充浏览器：不认识这些参数，直接退出。"""
    with pytest.raises(pytest.skip.Exception, match="浏览器启动不了.*退出码 [1-9]"):
        shoot(Path(sys.executable), tmp_path / "x.png", "git", "dark", SIZES[1])
    assert list(temp.iterdir()) == []


def test_browser_that_cannot_be_created_is_skipped_with_reason(tmp_path, temp, monkeypatch):
    """创建进程就失败：只模拟这个错误，不真的启动任何程序。"""
    exe, tried = tmp_path / "gone.exe", []

    def popen(argv, **kwargs):
        tried.append(argv[0])
        raise FileNotFoundError(2, "找不到指定的文件")

    monkeypatch.setattr(agents.subprocess, "Popen", popen)
    with pytest.raises(pytest.skip.Exception, match="浏览器启动不了.*找不到指定的文件"):
        shoot(exe, tmp_path / "x.png", "git", "dark", SIZES[1])
    assert tried == [str(exe)] and list(temp.iterdir()) == []


def test_static_changed_looks_at_tracked_and_untracked_files(repo, monkeypatch):
    changed = static_changed.__wrapped__  # 不用缓存的结果
    monkeypatch.setattr("tests.test_shots.ROOT", repo)
    page = repo / "nexus" / "static" / "v5.html"
    page.parent.mkdir(parents=True)
    page.write_text("1", encoding="utf-8")
    assert changed()  # 未跟踪
    commit_all(repo, "page")
    (repo / "app.py").write_text("print('别处的改动')\n", encoding="utf-8")
    assert not changed()
    page.write_text("2", encoding="utf-8")
    assert changed()


def fake_exe(base: Path, exe: Path) -> Path:
    path = base / exe
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")
    return path


def test_find_browser_uses_only_fixed_install_paths(tmp_path, monkeypatch):
    here, installed = tmp_path / "here", tmp_path / "installed"
    here.mkdir()
    monkeypatch.chdir(here)
    for name in ("msedge.exe", "chrome.exe", "msedge", "chrome"):  # 当前目录和 PATH 里的同名程序
        (here / name).write_bytes(b"")
    for exe in EXES:
        fake_exe(here, exe)
    monkeypatch.setenv("PATH", str(here))
    for name in BASES:
        monkeypatch.delenv(name, raising=False)
    assert find_browser() is None
    for value in ("", ".", str(here)):  # 变量是空的、相对路径，或者就指向当前目录
        for name in BASES:
            monkeypatch.setenv(name, value)
        assert find_browser() is None, value
    monkeypatch.setattr("tests.test_shots.ROOT", tmp_path / "repo")  # 指向项目目录
    for exe in EXES:
        fake_exe(tmp_path / "repo" / "tools", exe)
    monkeypatch.setenv("PROGRAMFILES", str(tmp_path / "repo" / "tools"))
    assert find_browser() is None
    chrome = fake_exe(installed, EXES[1])
    monkeypatch.setenv("LOCALAPPDATA", str(installed))
    assert find_browser() == chrome
    edge = fake_exe(installed, EXES[0])
    assert find_browser() == edge  # 两个都有时用 Edge


MAPS = re.compile(r"/api/trails|.*/api/auto/state\.(tasks|tests|starts|candidates|limited|assignments|dirs|usage\.\w+\.others)")  # 键是任务号或名称，不是字段
WHEN_NEEDED = {"missing_commands", "dirty", "start_error"}  # /api/auto/state 只在有可以自动开工的任务时才返回


def fields(value, path: str, records: dict, types: dict) -> None:
    """records：路径 → 那里每个对象的字段名；types：路径 → 出现过的值类型（空值不算）。列表和 MAPS 的各项合并到同一个路径。"""
    if isinstance(value, dict):
        if MAPS.fullmatch(path):
            for v in value.values():
                fields(v, path + "{}", records, types)
            return
        records.setdefault(path, []).append(set(value))
        for k, v in value.items():
            fields(v, f"{path}.{k}", records, types)
    elif isinstance(value, list):
        for v in value:
            fields(v, path + "[]", records, types)
    elif value is not None:
        types.setdefault(path, set()).add("数字" if type(value) in (int, float) else type(value).__name__)


def differences(sample, real, path: str) -> list[str]:
    (mine, my_types), (theirs, real_types) = ({}, {}), ({}, {})
    fields(sample, path, mine, my_types)
    fields(real, path, theirs, real_types)
    out = [f"{p}：只有{'示例数据' if p in mine else '真实接口'}里有内容，对不上" for p in sorted(mine.keys() ^ theirs.keys())]
    for p in sorted(mine.keys() & theirs.keys()):
        a, b, always = set().union(*mine[p]), set().union(*theirs[p]), set.intersection(*theirs[p])
        optional = WHEN_NEEDED if p.endswith("/api/auto/state") else set()
        out += [f"{p}.{k}：示例数据多了这个字段" for k in sorted(a - b - optional)] + [f"{p}.{k}：示例数据少了这个字段" for k in sorted(b - a - optional)]
        out += [f"{p}.{k}：真实接口每一项都有，示例数据有的项没有" for k in sorted((always & a) - set.intersection(*mine[p]))]
    return out + [f"{p}：类型不同，示例 {my_types[p]}，真实 {real_types[p]}" for p in sorted(my_types.keys() & real_types.keys())
                  if not my_types[p] <= real_types[p]]


REPLIES = {  # 三家 CLI 的原始输出；agy 失败，群里会多一条系统消息
    "claude": json.dumps({"type": "result", "result": data.PLAN, "total_cost_usd": 0.1, "usage": {"input_tokens": 10, "output_tokens": 5}}),
    "codex": "\n".join(map(json.dumps, [
        {"type": "item.completed", "item": {"type": "agent_message", "text": "看过了"}},
        {"type": "turn.completed", "usage": {"input_tokens": 10, "cached_input_tokens": 4, "output_tokens": 5}}])),
    "agy": json.dumps({"status": "ERROR", "error": "额度用完"}),
}


def fake_invoke(member, *args) -> agents.Result:
    text, used = agents.parse_output(member.format, REPLIES[member.key])
    return agents.Result(text, used, 1200)


def quota_samples() -> dict:
    """tests/fixtures/quota 里三家的真实样本，重置时间挪到以后（过期的窗口接口会换成另一种格式）。"""
    raw = {a: json.loads((Path(__file__).parent / "fixtures" / "quota" / f"{a}.json").read_text(encoding="utf-8"))["sample"] for a in ("claude", "codex", "agy")}
    text = json.dumps({**raw, "claude": raw["claude"][0]})
    return json.loads(re.sub(r'"reset_time": "[^"]*"', '"reset_time": "2999-01-01T00:00:00Z"', re.sub(r'"resetsAt": \d+', f'"resetsAt": {int(time.time()) + 9000}', text)))


@pytest.fixture
def real_api(project, dbp, tmp_path, nexus_data, monkeypatch):  # noqa: F811
    """在临时项目里建一个真实的看板（CLI 换成假的，不监听端口），走一遍流程，让每个接口都有内容可比。"""
    monkeypatch.setattr(agents, "locate", lambda name, untrusted=(): (name, None))
    monkeypatch.setattr(agents, "invoke", fake_invoke)
    shutil.copyfile(TEMPLATES / "auto" / "first.md", project / ".nexus" / "auto" / "first.md")
    git(project, "add", ".nexus")
    git(project, "commit", "-q", "--no-verify", "-m", "first.md")
    enable_tests(project, "shot workbench-1280.png", "pass")
    with open(project / ".git" / "info" / "exclude", "a", encoding="utf-8") as f:  # 假测试命令读写的文件不算改动
        f.write("\nmode.txt\nruns.txt\npid.txt\nruntime/\n.nexus/chat/\n")
    app = web.create_app(nx_config.Config(project=project, db=dbp, agent=None, stale_min=45, web_port=8765))
    git(project, "add", ".nexus/chat.toml")
    git(project, "commit", "-q", "--no-verify", "-m", "chat config")
    # 上游直接写成本地的跟踪引用和配置，不执行 git push；远程地址并不存在，只用来显示
    branch = git(project, "symbolic-ref", "--short", "HEAD").strip()
    git(project, "remote", "add", "origin", str(tmp_path / "remote.git"))
    git(project, "update-ref", f"refs/remotes/origin/{branch}", "HEAD")
    git(project, "config", f"branch.{branch}.remote", "origin")
    git(project, "config", f"branch.{branch}.merge", f"refs/heads/{branch}")

    def ok(response) -> dict:
        assert response.status_code == 200, response.text
        return response.json()

    g, auto = Git(project), app.state.auto
    with board(app) as c:
        nx.create_batch(dbp, {"a": ("改版本", "## 验收标准\n- 通过", []), "b": ("等前一个", "## 验收标准\n- 通过", ["a"])})
        for verdict in ("fail", "pass"):  # 打回一次再通过
            nx.claim(dbp, g, "claude", 1)
            nx.add_note(dbp, "claude", 1, "进展")
            (project / "app.py").write_text(f"print('hi')\nprint('{verdict}')\n", encoding="utf-8")
            (project / "new.py").write_text("x = 1\n", encoding="utf-8")
            nx.submit(dbp, g, "claude", 1, "完成")
            nx.claim(dbp, g, "codex", 1)
            nx.submit(dbp, g, "codex", 1, "看过了", verdict=verdict, findings="还差一点" if verdict == "fail" else None)
        ok(c.post("/api/auto/tasks", json={"title": "自动开工", "spec": "## 验收标准\n- 通过", "implementer": "claude", "auto_start": True, "reviewer": "codex"}))
        ok(c.post("/api/agents/agy", json={"limited_until": "2999-01-01T00:00:00+00:00", "memo": "额度用完"}))
        ok(c.post("/api/auto/tasks/T-001/test"))
        wait_until(lambda: not auto.running, "测试结束")
        samples, poller = quota_samples(), usage.Poller(auto)
        poller.query = lambda name: usage.parse(name, samples[name])
        for name in usage.ACTIVE:
            poller.refresh(name, force=True)
        usage.claude(auto.root, json.dumps(samples["claude"]), None)
        key = ok(c.post("/api/auth/keys", json={"name": "示例助手"}))["key"]
        assert c.post("/api/push", json={}, headers={"Authorization": f"Bearer {key}"}).status_code == 403  # 「等你确认」里有一条
        monkeypatch.setattr(api, "encrypt", str.encode)  # 只比字段，不用真的加密
        monkeypatch.setattr(api, "decrypt", bytes.decode)
        for cli, prices in (("claude", None), ("codex", {"input": 1, "cached": 0.1, "output": 8})):
            ok(c.post("/api/connections", json={"name": cli, "cli": cli, "key": "x" * 20, "model": "", "daily_usd": 5, "prices": prices}))
        ok(c.post("/api/chat/groups", json={"name": "界面走查", "kind": "project"}))
        ok(c.post("/api/chat/messages", json={"text": "@所有人 看一下"}))
        run = app.state.chat.get()
        wait_until(lambda: run.idle() and len(run.store.all()) >= 4, "三个成员都有结果")
        yield lambda path: ok(c.get(path))
    auto.close()


def real_hub(tmp_path: Path, nexus_data: Path) -> dict:
    """总入口的项目列表：真实的扫描结果，只是不拉起子进程，状态直接设好。"""
    home, root = tmp_path / "install", tmp_path / "projects"
    home.mkdir()
    register(nexus_data, hub_project(root, "alpha"), hub_project(root, "beta"), hub_project(root, "loose", attached=False))
    h = hub.Hub(nexus_data, home, 8765)
    h.children = h.scan()
    (tmp_path / "beta.log").write_text("启动失败\n", encoding="utf-8")
    h.find("beta").log = tmp_path / "beta.log"
    h._set(h.find("alpha"), "running")
    h._set(h.find("beta"), "stopped", "看板子进程已退出（退出码 1）")
    try:
        return h.listing()
    finally:
        h.close()


def real_doctor(monkeypatch) -> dict:
    """环境检查做完以后的状态（T-145）：真的走一遍，只是不启动外部程序。"""
    monkeypatch.setattr(doctor, "run", lambda argv: (1, ""))
    check = hub.Check()
    check.start()
    wait_until(lambda: not check.state()["running"], "检查结束")
    return check.state()


def test_sample_fields_match_real_api(real_api, tmp_path, nexus_data, monkeypatch):
    """示例数据里每个接口的字段和真实接口一致（多一个、少一个、类型不同都不行）。"""
    special = {"/api/hub/projects": lambda: real_hub(tmp_path, nexus_data), "/api/hub/doctor": lambda: real_doctor(monkeypatch)}  # 只有总入口有
    real = {path: path for path in data.ROUTES} | {
        "/api/tasks/T-104": "/api/tasks/T-001?packet=0", "/api/tasks/104/diff": "/api/tasks/1/diff",
        "/api/tasks/104/diff/file": "/api/tasks/1/diff/file?path=app.py", "/api/tasks/104/shots": "/api/tasks/1/shots",
        "/p/shop/api/state": "/api/state", "/p/shop/api/auto/state": "/api/auto/state",
        "/p/shop/api/auto/ready": "/api/auto/ready"}
    bad = []
    for path, sample in data.ROUTES.items():
        found = special[path]() if path in special else real_api(real[path])
        bad += differences(sample, found, path)
    assert not bad, "\n".join(bad)


def test_field_comparison_notices_changes():
    real = {"tasks": [{"id": 1, "title": "a", "owner": None}, {"id": 2, "title": "b", "owner": "x", "note": "c"}]}
    assert differences(real, real, "/x") == []
    assert differences({"tasks": [{"id": 1, "title": "a", "owner": "x", "note": "c", "extra": 1}]}, real, "/x") == ["/x.tasks[].extra：示例数据多了这个字段"]
    assert differences({"tasks": [{"id": 1, "owner": "x", "note": "c"}]}, real, "/x") == ["/x.tasks[].title：示例数据少了这个字段"]
    assert differences({"tasks": [{"id": "1", "title": "a", "owner": "x", "note": "c"}]}, real, "/x") == ["/x.tasks[].id：类型不同，示例 {'str'}，真实 {'数字'}"]
    assert differences({"tasks": []}, real, "/x") == ["/x.tasks[]：只有真实接口里有内容，对不上"]


def test_sample_covers_required_cases():
    """示例数据里要有在途任务、打回过的任务、长标题和长消息。"""
    assert data.STATE["in_flight"] in data.TASKS and data.STATE["in_flight"]["status"] == "approve"
    assert any(e["action"] == "review_fail" for e in data.TRAILS["T-104"]) and any(e["action"] == "review_fail" for e in data.TRAILS["T-105"])
    assert max(len(t["title"]) for t in data.TASKS) >= 80 and max(len(m["text"]) for m in data.MESSAGES) >= 600
    kept = [s for s in SHOTS if s[0] not in APART]
    assert len(kept) == 24 <= shots.MAX_FILES and len({shot_name(*s) for s in SHOTS}) == len(SHOTS) == 58
    assert {(page, size) for page, _, size in kept} >= {(page, size) for page in data.GUIDES for size in SIZES}  # 向导四步的两种宽度都收
    assert {(page, size) for page, _, size in kept} >= {(page, size) for page in ("workbench-en", "tasks-en", "login-en") for size in SIZES}  # 英文界面也是
    assert {(page, size) for page in set(PAGES) - set(data.VARIANTS) if not page.endswith("-en") for size in SIZES} <= {(data.sample_name(page), size) for page, _, size in SHOTS if page.endswith("-en")}  # 每个页面都有英文的，两种宽度
    assert set(data.POSTS) <= set(data.VARIANTS) <= set(PAGES) and all(shots.NAME.fullmatch(shot_name(*s) + ".png") for s in SHOTS)
    assert set(data.STORAGE) <= set(data.GUIDES) <= set(PAGES)


def test_guide_samples_have_only_real_fields():
    """向导的示例从上面核对过的接口改来：没有多出字段，类型也一样。"""
    for name, routes in data.GUIDES.items():
        for path, sample in routes.items():
            assert [d for d in differences(sample, data.ROUTES[path], path) if "多了" in d or "类型不同" in d] == [], (name, path)


def dir_facts(state: dict, auto: dict) -> tuple[dict, dict, set]:
    """任务目录有关的字段（T-109）：/api/state 的、/api/auto/state 的，以及出现了哪几种状态。"""
    tasks = [{k: t[k] for k in ("prepare", "merge", "behind") if k in t} for t in state["tasks"]]
    seen = {t["merge"]["step"] for t in tasks if "merge" in t} | {"prepare" for t in tasks if t["prepare"]}
    seen |= {f"{t['status']} 落后" for t in state["tasks"] if t.get("behind", {}).get("count")} | {"同步规则" for t in tasks if t.get("behind", {}).get("can")}
    seen |= {t["status"] for t in state["tasks"] if t["key"] in auto["dirs"]}
    return {"flow": state["flow"], "tasks": tasks}, {"dirs": auto["dirs"]}, seen


SEEN = {  # 每组示例里正好有哪几种状态
    "merging": {"prepare", "clean", "committed", "approve"}, "taskdir": {"prepare", "clean", "doing"},
    "syncrules": {"clean", "todo", "review", "todo 落后", "review 落后", "同步规则"},
    "choice": {"clean", "approve", "approve 落后"}, "conflict": {"clean", "approve", "approve 落后", "committed", "todo", "todo 落后", "同步规则"},
}


def test_dir_samples_match_real_api(repo, dbp, nexus_data, monkeypatch):
    """任务目录和同步的示例和真实接口一致：真的走一遍，在「已提交未合并」「正在做」「可以同步规则」「要人选择」「有冲突」时各取一次。"""
    git(repo, "branch", "-M", "main")
    put_flow(repo, ON)
    g, real = Git(repo), {}
    for title in ("待清理", "已提交", "正在做", "可以准备"):
        nx.create_task(dbp, title, "规格")

    def start(tid: int) -> Path:
        where = Path(worktree.prepare(dbp, g, tid)["worktree"])
        nx.claim(dbp, g, "codex", tid)
        (where / f"{tid}.txt").write_text("x\n", encoding="utf-8")
        return where

    def passed(tid: int) -> Path:
        where = start(tid)
        nx.submit(dbp, g, "codex", tid, "做完")
        nx.claim(dbp, g, "claude", tid)
        nx.submit(dbp, g, "claude", tid, "通过", verdict="pass")
        return where

    def busy(*args):
        raise nx.NexusError("被占用")

    monkeypatch.setattr(worktree, "clean_task", busy)
    with board(web.create_app(nx_config.Config(project=repo, db=dbp, agent=None, stale_min=45, web_port=8765))) as c:
        def look(name: str) -> None:
            real[name] = dir_facts(c.get("/api/state").json(), c.get("/api/auto/state").json())

        passed(1)
        r = c.post("/api/tasks/1/commit", json={"message": "feat: 一 (T-001)", "tests_confirmed": True})
        assert r.status_code == 200, r.text
        commit_all(passed(2), "自己提交")
        look("merging")
        nx.reject(dbp, 2, "再改改")
        where = start(3)
        look("taskdir")

        def advance(rel: str, text: str) -> None:  # 目标分支上有了新提交
            (repo / rel).write_text(text, encoding="utf-8")
            git(repo, "add", "--", rel)
            git(repo, "commit", "-q", "--no-verify", "-m", rel)

        def judged() -> dict:
            return c.get("/api/tasks/3/commit-preview").json()

        nx.submit(dbp, g, "codex", 3, "做完")
        advance("SPEC.md", "新的规格\n")
        look("syncrules")
        nx.claim(dbp, g, "claude", 3)
        nx.submit(dbp, g, "claude", 3, "通过", verdict="pass")
        look("choice")
        previews = {"choice": judged()}
        advance("3.txt", "main 也加了\n")
        commit_all(where, "自己提交")
        look("conflict")
        previews["conflict"] = judged()
        r = c.post("/api/tasks/3/sync", json={"message": "feat: 三 (T-003)", "tests_confirmed": True})
        assert r.status_code == 200, r.text
        [sample] = data.POSTS["conflict"].values()
        assert (r.json()["result"], r.json()["conflicts"]) == (sample["result"], ["3.txt"])
        assert differences(sample, r.json(), "sync") == []
    for name, found in previews.items():
        sample, tests = data.VARIANTS[name]["/api/tasks/104/commit-preview"], {"tests": None, "files": []}
        assert sample["sync"]["result"] == found["sync"]["result"] and sample["committed"] is found["committed"], name
        # 这里没有配置 [tests]，没有测试结果；清单里有没有文件看提交过没有。两项都另有测试，不比
        assert differences({**sample, **tests}, {**found, **tests}, "commit-preview") == [], name
        assert re.sub(r"[0-9a-f]{12}", "", sample["merge"]["problems"][0]) == re.sub(r"[0-9a-f]{12}", "", found["merge"]["problems"][0]), name
    assert set(SEEN) == set(data.VARIANTS)
    for name, routes in data.VARIANTS.items():
        state, auto, seen = dir_facts(routes["/api/state"], routes["/api/auto/state"])
        assert differences(state, real[name][0], "/api/state") + differences(auto, real[name][1], "/api/auto/state") == [], name
        assert seen == SEEN[name] and seen <= real[name][2], name
        shape = [{re.sub(r"任务目录 .*，", "任务目录 X，", re.sub(r"T-\d+|（[0-9a-f]{12}）", "", t["merge"]["text"])) for t in tasks if "merge" in t}
                 for tasks in (state["tasks"], real[name][0]["tasks"])]
        assert shape[0] == shape[1], name  # 文字的写法也一样
