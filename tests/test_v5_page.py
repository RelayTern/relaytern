"""V5 工作台页面骨架（/ 和 /v5）：路由、标志和图标、不引用外部地址、不写死设计稿的示例值、群聊页的嵌入模式。
页面脚本里的函数直接用 node 运行（做法同 test_chat_page.py）。"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from urllib.parse import unquote

import pytest

from nexus import config, web
from tests.test_chat_images import NODE, PAGE as CHAT_PAGE
from tests.test_chat_page import FAKE_DOM

from .conftest import board

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "nexus" / "static"
V5 = (STATIC / "v5.html").read_text(encoding="utf-8")
V5_SCRIPT = V5[V5.index("<script>"):V5.index("</script>")]
DESIGN = ROOT / "docs" / "design"


@pytest.fixture
def client(repo, dbp):
    cfg = config.Config(project=repo, db=dbp, agent=None, stale_min=45, web_port=8765)
    with board(web.create_app(cfg)) as c:
        yield c


def svg_paths(svg: str) -> tuple:
    """SVG 的 viewBox，和每条 path 除颜色（fill、class）以外的属性；属性引号单双都认。"""
    attrs = [dict(re.findall(r"""([\w-]+)=["']([^"']*)["']""", tag)) for tag in re.findall(r"<path[^>]*>", svg)]
    return re.search(r"""viewBox=["']([^"']+)""", svg)[1], [{k: v for k, v in a.items() if k not in ("fill", "class")} for a in attrs]


def test_home_serves_v5_with_logo_and_icon(client):
    r = client.get("/")
    assert r.status_code == 200 and "text/html" in r.headers["content-type"]
    assert r.text == V5
    logo = re.search(r'<svg[^>]*aria-label="RelayTern".*?</svg>', r.text, re.S)
    assert logo and 'role="img"' in logo.group()
    icon = re.search(r'<link rel="icon" type="image/svg\+xml" href="(data:image/svg\+xml,[^"]+)">', r.text)
    assert icon, "浏览器标签图标应是 data:image/svg+xml 的 link rel=icon"
    # 顶栏标志和标签图标的图形都与设计文件一致（T-148）；鸟身和嘴的先后也不能反
    design = (DESIGN / "relaytern-logo.svg").read_text(encoding="utf-8")
    assert len(svg_paths(design)[1]) == 2 and svg_paths(logo.group()) == svg_paths(design)
    assert re.findall(r'<path class="([\w-]+)"', logo.group()) == ["logo-bird", "logo-beak"]
    assert ".logo-bird { fill: var(--logo-bird); }" in r.text and ".logo-beak { fill: var(--logo-beak); }" in r.text
    favicon = unquote(icon.group(1).removeprefix("data:image/svg+xml,"))
    assert svg_paths(favicon) == svg_paths(design) and "xmlns='http" in favicon
    assert re.findall(r"<path class='(\w)'", favicon) == ["b", "k"]
    light, dark = favicon.split("@media (prefers-color-scheme:dark)")  # 平时用设计文件里的颜色，系统是深色时用浅色的
    assert re.findall(r'fill="(#\w+)"', design) == re.findall(r"fill:(#\w+)", light) and re.findall(r"fill:(#\w+)", dark) == ["#c3b5ff", "#ff9d62"]
    for page in ("chat.html", "login.html"):  # 群聊页和登录页的标签图标是同一个
        assert icon.group() in (STATIC / page).read_text(encoding="utf-8"), page


def test_v5_bookmark_matches_home(client):
    bookmark = client.get("/v5")
    assert bookmark.status_code == 200 and bookmark.content == client.get("/").content


def test_v5_has_no_unprefixed_home_link():
    assert not re.search(r"""\bhref\s*[=:]\s*["'`]/["'`]""", V5, re.I)


def test_v5_has_no_external_addresses():
    """没有 http:// / https:// 地址、外链脚本、样式、字体和图片；样式和脚本都写在页面里。"""
    assert not re.search(r"https?://", V5, re.I)
    assert not re.search(r"""(src|href)\s*=\s*["']?(https?:)?//|url\(\s*["']?(https?:)?//|@import|@font-face""", V5, re.I)
    assert not re.search(r"<script[^>]+src=|<link(?![^>]*rel=\"icon\")", V5)
    assert len(re.findall(r"<link\b", V5)) == 1


def test_v5_has_no_design_sample_values():
    """设计稿里的示例数字不出现：12 / 50、T-038、38 都没有。标志的路径坐标照抄设计稿（如 38.4），那是图形数据不是示例值，
    所以 38 按「独立的数」检查：前后不能紧挨数字或小数点。"""
    for sample in ("12 / 50", "T-038"):
        assert sample not in V5
    assert not re.search(r"(?<![\d.])38(?![\d.])", V5)
    for text in ("3 / 3 在线", "3 位成员", "工作台三栏布局", "Opus 5.5", "GPT-6.3", "Gemini 4", "main → origin/main", "8765"):
        assert text not in V5, text


def test_v5_static_text_matches_spec():
    for text in ("RelayTern <span>接力燕鸥</span>", "多模型协同开发平台", ">+ 新建会话</button>", "WORKSPACE",
                 "群聊成员只读 · 改代码走任务 · 实现方和评审方不同家 · 提交和推送只能由你点按钮", "成员只读",
                 "当前没有在途任务", "默认模型", "连接断开，正在重连", "/chat?embed=1&group=", "new EventSource(local(\"/api/stream\"))"):
        assert text in V5, text
    assert 'class="rail"' not in V5 and not re.search(r'<a [^>]*aria-disabled', V5)
    assert re.search(r'<a class="tab" href="#projects" id="tab-projects">(<svg.*?</svg>)项目</a>', V5)  # H1：项目入口可点
    assert re.search(r'<a class="tab" href="#tasks" [^>]*>.*?任务</a>', V5)
    assert re.search(r'<a class="tab" href="#git" id="tab-git">(<svg.*?</svg>)Git</a>', V5)  # T-048：Git 入口可点
    assert '<a class="tab" href="#security" id="tab-security"' in V5
    assert re.search(r'<a class="ib" href="#settings" [^>]*aria-label="设置"', V5)
    assert "@media (max-width: 1199.98px)" in V5
    assert "setInterval" in V5_SCRIPT and not re.search(r"setInterval\([^)]*api\(", V5_SCRIPT)  # 只重画已用时间，不轮询接口
    paths = re.findall(r'api\(["`](/api/[^"?`]+)', V5_SCRIPT)
    fetched = {re.sub(r"\${[^}]+}", "{id}", path) for path in paths}
    assert fetched == {"/api/state", "/api/auto/state", "/api/push/status", "/api/tasks/{id}", "/api/chat/state", "/api/auto/tasks",
                       "/api/tasks/{id}/diff", "/api/tasks/{id}/diff/file", "/api/git/overview", "/api/git/log",
                       "/api/auto/notify", "/api/agents/{id}", "/api/security/overview", "/api/security/confirmed",
                       "/api/hub/projects", "/api/hub/projects/{id}/start",  # H1：项目页（只读列表和「启动」）
                       "/api/hub/restart", "/api/hub/stop",  # T-103：由人点的重启和关闭看板
                       "/api/hub/attach/preview", "/api/hub/attach", "/api/hub/work-root",  # T-146：由人点的预览、接入和修改允许的工作根目录
                       "/api/hub/create",  # T-147：由人点的新建空项目
                       "/api/reply-lang",  # T-153：由人选的 AI 的回复语言
                       "/api/hub/doctor",  # T-145：环境检查，读状态，以及由人点的「开始检查」
                       "/api/auth/logout",  # T-134：由人点的「退出所有登录」
                       "/api/auth/keys", "/api/auth/keys/{id}/revoke",  # T-135：专用密钥的列表和作废（生成和授权走 keyAct）
                       "/api/connections", "/api/connections/{id}/edit", "/api/connections/{id}/key", "/api/connections/{id}/delete",  # T-140：API 接入，都由人点
                       "/api/connections/{id}/try",  # T-141：「试一下」，由人点
                       "/api/connections/use",  # T-142：由人选会员登录还是哪个接入
                       "/api/asks/{id}/dismiss", "/api/asks",  # T-136：由人点的「忽略」；T-139：专用密钥点的「请本人处理」
                       "/api/auto/ready", "/api/auto/on",  # T-154：向导第三步核对能不能开工（只读），以及由人点的「重新打开自动流转」
                       "/api/auto/stop",  # T-094：立即停止不走共用的确认框状态，直接请求
                       "/api/chat/groups",  # H5：新建、删除项目会话
                       "/api/tasks/{id}/shots",  # T-089：审查页的画面对比
                       "/api/tasks/{id}/prepare",  # T-109：由人点的「准备工作目录」
                       "/api/tasks/{id}/sync-rules", "/api/tasks/{id}/rereview",  # T-114：由人点的「同步规则」「重新评审」
                       "/api/trails"}  # T-077：任务页的接力线，一次读所有任务的事件


def test_chat_state_without_messages(client):
    """页面用最大的续页游标读群聊状态：只要群列表和成员，不拉历史消息。"""
    s = client.get("/api/chat/state?after=9007199254740991")
    assert s.status_code == 200 and s.json()["messages"] == [] and s.json()["groups"][0]["kind"] == "project"


def test_pages_serve_their_static_files(client):
    for path, name in (("/", "v5.html"), ("/v5", "v5.html"), ("/chat", "chat.html")):
        r = client.get(path)
        assert r.status_code == 200 and r.content == (STATIC / name).read_bytes(), path


def test_classic_board_is_gone(client):
    """旧看板已删除（T-125）：/classic 返回 404，nexus/ 里没有它的页面，也没有地方再引用它。"""
    assert client.get("/classic").status_code == 404
    files = [p for p in (ROOT / "nexus").rglob("*") if p.is_file() and "__pycache__" not in p.parts]
    assert STATIC / "v5.html" in files and STATIC / "index.html" not in files
    for path in files:
        assert not re.search(rb"classic|index\.html", path.read_bytes(), re.I), path


def js_function(script: str, name: str) -> str:
    start = script.index(f"function {name}(")
    depth, i = 0, script.index("{", script.index(")", start))
    while True:
        depth += {"{": 1, "}": -1}.get(script[i], 0)
        if depth == 0:
            return script[start:i + 1]
        i += 1


def run_node(tmp_path, source: str) -> object:
    script = tmp_path / "page.js"
    script.write_text(source, encoding="utf-8")
    out = subprocess.run([NODE, str(script)], capture_output=True, timeout=60)
    assert out.returncode == 0, out.stderr.decode("utf-8", "replace")
    return json.loads(out.stdout)


EMBED_HARNESS = r"""
const res = {};
for (const search of ["?embed=1&group=g-1", "?group=main", "", "?embed=0", "?embed=true"]) {
  globalThis.location = { search };
  document.body = new FakeEl("body");
  res[search] = [embedMode(), document.body.className];
}
console.log(JSON.stringify(res));
"""


@pytest.mark.skipif(NODE is None, reason="需要 node 才能直接运行页面脚本里的函数")
def test_chat_embed_mode_hides_nav_and_group_list(tmp_path):
    """/chat?embed=1：body 加上 embed，隐藏顶栏导航、群列表和右栏，保留标题行（群名、搜索、暂停、停止）、消息区和输入框；不带 embed=1 时三栏都显示。"""
    script = CHAT_PAGE[CHAT_PAGE.index("<script>"):CHAT_PAGE.index("</script>")]
    res = run_node(tmp_path, js_function(script, "embedMode") + FAKE_DOM + EMBED_HARNESS)
    assert res == {"?embed=1&group=g-1": [True, "embed"], "?group=main": [False, ""], "": [False, ""],
                   "?embed=0": [False, ""], "?embed=true": [False, ""]}
    assert re.search(r"^embedMode\(\);$", script, re.M)  # 页面脚本一开始就调用
    css = CHAT_PAGE[CHAT_PAGE.index("<style>"):CHAT_PAGE.index("</style>")]
    hide = re.search(r"^  (body\.embed [^{]*)\{ display: none; \}$", css, re.M)
    assert hide and {s.strip() for s in hide.group(1).split(",")} == {
        "body.embed header.topbar", "body.embed .col-left", "body.embed .col-right"}
    # 不带 embed 时没有任何规则生效：新增的样式都限定在 body.embed 下
    added = [line for line in css.splitlines() if "embed" in line and not line.strip().startswith("/*")]
    assert added and all(line.strip().startswith("body.embed") for line in added)
    assert 'id="log"' in CHAT_PAGE and 'id="input"' in CHAT_PAGE


V5_FUNCTIONS = ("trKey", "tr", "agentMeta", "actorName", "fmtShortTime", "elapsed", "isActiveLimit", "isOnline", "agentStatus", "reviewerOf",
                "agentRole", "stageMarks", "modelOf", "recentTasks")
V5_HARNESS = r"""
let EN = null;  // 中文界面（T-150）
const IN_FLIGHT = ["doing", "review", "reviewing", "approve"];
const STAGES = [["todo", "待领取"], ["doing", "实现中"], ["review", "待评审"], ["reviewing", "评审中"], ["approve", "待人工确认"], ["done", "已完成"]];
const AGENT_META = { codex: { label: "Codex" }, claude: { label: "Claude" }, agy: { label: "Antigravity" } };
const ago = (min) => new Date(Date.now() - min * 60000).toISOString();
const later = new Date(Date.now() + 3600000).toISOString();
const tasks = [
  { id: 1, key: "T-001", title: "一", status: "done", updated_at: "2026-01-01T00:00:00" },
  { id: 2, key: "T-002", title: "二", status: "done", updated_at: "2026-01-03T00:00:00" },
  { id: 3, key: "T-003", title: "三", status: "done", updated_at: "2026-01-02T00:00:00" },
  { id: 4, key: "T-004", title: "四", status: "reviewing", owner: "claude", implementers: "codex", claimed_at: ago(5) },
  { id: 5, key: "T-005", title: "五", status: "todo" },
];
const out = {};
out.status = [
  { name: "claude", last_seen_at: ago(1) },                              // 持有评审中的任务
  { name: "codex", last_seen_at: ago(1), limited_until: later },          // 限流中
  { name: "agy", last_seen_at: null },                                    // 从未活动：离线
  { name: "x", last_seen_at: ago(30) },                                   // 超过 5 分钟、没到 stale_min：空闲
  { name: "y", last_seen_at: ago(50) },                                   // 超过 stale_min：离线
  { name: "z", last_seen_at: ago(1), limited_until: "2020-01-01T00:00:00" },  // 过期的限流不算
].map((a) => { const s = agentStatus(a, tasks, 45); return [s.text.startsWith("限流至 ") ? "限流至" : s.text, s.task && s.task.key]; });
out.online = [ago(1), ago(44), ago(46), null, "坏时间"].map((t) => isOnline(t, 45));
const f = tasks[3];
const events = [
  { id: 1, actor: "human", from_status: null, to_status: "todo", created_at: "2026-01-01T09:00:00" },
  { id: 2, actor: "codex", from_status: "todo", to_status: "doing", created_at: "2026-01-01T09:01:00" },
  { id: 3, actor: "codex", from_status: "doing", to_status: "review", created_at: "2026-01-01T09:02:00" },
  { id: 4, actor: "claude", from_status: "review", to_status: "reviewing", created_at: "2026-01-01T09:03:00" },
  { id: 5, actor: "claude", from_status: "reviewing", to_status: "todo", created_at: "2026-01-01T09:04:00" },  // 打回
  { id: 6, actor: "codex", from_status: "todo", to_status: "doing", created_at: "2026-01-01T09:05:00" },
  { id: 7, actor: "codex", from_status: "doing", to_status: "doing", created_at: "2026-01-01T09:06:00" },     // 重新领取：不算
  { id: 8, actor: "codex", from_status: "doing", to_status: "review", created_at: "2026-01-01T09:07:00" },
  { id: 9, actor: "agy", from_status: "review", to_status: "reviewing", created_at: "2026-01-01T09:08:00" },
];
const m = stageMarks("reviewing", events);
out.stages = [m.cur, m.marks.map((e) => e && e.id)];
out.approve = stageMarks("approve", events.concat({ id: 10, actor: "agy", from_status: "reviewing", to_status: "approve" })).marks.map((e) => e && e.id);
out.roles = ["codex", "claude", "agy"].map((n) => agentRole(n, f, events));
out.approveRoles = ["codex", "claude", "agy"].map((n) => agentRole(n, { ...f, status: "approve", owner: null }, events));
out.noRole = agentRole("codex", null, events);
out.actors = ["human", "agy", "someone"].map(actorName);
out.models = [["claude", "-p", "--model", "opus"], ["codex", "exec", "--model=gpt-x"], ["agy", "-m"], ["claude"], []].map((command) => modelOf({ command }));
out.recent = recentTasks(tasks).map((t) => t.key);
out.elapsed = [elapsed(ago(0.5)), elapsed(ago(12)), elapsed(ago(125)), elapsed(null), elapsed("坏时间")];
console.log(JSON.stringify(out));
"""


@pytest.mark.skipif(NODE is None, reason="需要 node 才能直接运行页面脚本里的函数")
def test_v5_status_rules(tmp_path):
    """Agent 状态和任务看板的规则一致；阶段只显示最近一轮的进入事件；身份只看在途任务；模型名取自群聊成员命令。"""
    res = run_node(tmp_path, "\n".join(js_function(V5_SCRIPT, n) for n in V5_FUNCTIONS) + V5_HARNESS)
    assert res["status"] == [["评审中", "T-004"], ["限流至", None], ["离线", None], ["空闲", None], ["离线", None], ["空闲", None]]
    assert res["online"] == [True, True, False, False, False]
    assert res["stages"] == [3, [5, 6, 8, 9, None, None]]
    assert res["approve"] == [5, 6, 8, 9, 10, None]
    assert res["roles"] == ["实现方", "评审方", ""]  # 评审中：评审方就是持有者 claude
    assert res["approveRoles"] == ["实现方", "", "评审方"]  # 待人工确认：最后一次领取评审的是 agy
    assert res["noRole"] == ""
    assert res["actors"] == ["人工", "Antigravity", "someone"]
    assert res["models"] == ["opus", "gpt-x", "默认模型", "默认模型", "默认模型"]
    assert res["recent"] == ["T-004", "T-002", "T-003"]
    assert res["elapsed"] == ["不到 1 分", "12 分", "2 小时 5 分", "", ""]


RENDER_FUNCTIONS = ("trKey", "tr", "stageName", "el", "put", "agentMeta", "actorName", "fmtShortTime", "elapsed", "unconfigured", "autoNotice", "startInfo", "testInfo", "dirInfo", "mergeInfo", "compared", "renderGit", "renderTask",
                    "live", "needsSync", "behindInfo", "conflictOf", "conflictInfo", "syncError")
RELAY = V5_SCRIPT[V5_SCRIPT.index("// ---------- 接力线（T-077）"):V5_SCRIPT.index('let planShown = "";')]  # 当前任务里的接力线：常量和函数整段取出
RENDER_HARNESS = r"""
document.createElementNS = (ns, tag) => document.createElement(tag);
document.documentElement = { dataset: {} };
const IN_FLIGHT = ["doing", "review", "reviewing", "approve"];
class StrictEl extends FakeEl {  // 和浏览器一样：replaceChildren / append 收到的非节点都会变成文字，这里遇到 null / false 直接报错
  setAttribute(k, v) { this[k] = v; }
  addEventListener() {}
  replaceChildren(...k) { if (k.some((c) => c == null || c === false)) throw new Error("replaceChildren 收到空项"); super.replaceChildren(...k); }
}
const Node = FakeEl, patch = put;  // 就地更新只影响节点留不留，不影响内容，在 test_v5_steady.js 里测
document.createElement = (tag) => new StrictEl(tag);
const STAGES = [["todo", "待领取"], ["doing", "实现中"], ["review", "待评审"], ["reviewing", "评审中"], ["approve", "待人工确认"], ["done", "已完成"]];
const AGENT_META = {}, UNCONFIGURED = "未配置自动流转";
const boxes = { git: new StrictEl("div"), task: new StrictEl("div"), "task-head": new StrictEl("div") };
const $ = (id) => boxes[id];
let S = null, A = null, P = null, D = null, syncNote = null;
const ERR = {};
const lines = (n) => n.children.map(text);
const NO_CMP = "本地没有 origin/main 的远程跟踪分支，无法比较，请在命令行处理";
const out = { git: [], task: [] };
for (const p of [
  { branch: "main", remote: "origin", upstream: "main", ahead: 2, behind: 0, problem: null },           // 正常：有要推送的提交
  { branch: "main", remote: "origin", upstream: "main", ahead: 0, behind: 0, problem: "没有要推送的提交" },  // 比较过的 0 照常显示
  { branch: "main", remote: "origin", upstream: "main", ahead: 1, behind: 3, problem: "落后" },
  { branch: "main", remote: "origin", upstream: "main", ahead: 0, behind: 0, problem: NO_CMP },          // 无法比较：不显示数量
  { branch: "dev", remote: null, upstream: null, ahead: 0, behind: 0, problem: "没有上游" },
  { branch: null, remote: null, upstream: null, ahead: 0, behind: 0, problem: "detached" },
]) { P = p; renderGit(); out.git.push(lines(boxes.git)); }
S = { in_flight: { key: "T-004", title: "四", status: "doing" } };
const events = [{ id: 1, actor: "human", from_status: null, to_status: "todo", created_at: "2026-01-01T09:00:00" }];
for (const [a, d, err] of [[{ max_rounds: 3, tasks: { "T-004": { rounds: 2 } } }, { events }, ""], [null, { events }, ""], [null, null, "坏了"], [null, null, ""]]) {
  A = a; D = d; ERR.detail = err; renderTask(); out.task.push(lines(boxes.task));
}
console.log(JSON.stringify(out));
"""


@pytest.mark.skipif(NODE is None, reason="需要 node 才能直接运行页面脚本里的函数")
def test_v5_git_and_task_cards_skip_missing_data(tmp_path):
    """拿不到的数据不显示：Git 卡片和当前任务卡片不会把空项交给 replaceChildren（浏览器会显示成「null」）；
    /api/push/status 报「无法比较」时，没算过的 ahead / behind 不当成数字显示，只显示原因；比较过的 0 照常显示。"""
    res = run_node(tmp_path, "const trMsg = Object.assign((text) => text, { path: (text) => text });\n" + "\n".join(js_function(V5_SCRIPT, n) for n in RENDER_FUNCTIONS)
                   + '\nconst location = { hash: "" };\nlet EN = null;\n' + RELAY + FAKE_DOM + RENDER_HARNESS)
    no_cmp = "本地没有 origin/main 的远程跟踪分支，无法比较，请在命令行处理"
    assert res["git"] == [
        ["main → main", "待推送 2 个提交"],
        ["main → main", "待推送 0 个提交"],
        ["main → main", "待推送 1 个提交", "落后上游 3 个提交", "问题：落后"],
        ["main → main", f"问题：{no_cmp}"],
        ["dev → 没有上游分支", "问题：没有上游"],
        ["问题：detached"],
    ]
    for card in res["task"]:
        assert len(card) == len([c for c in card if c]) and not any("null" in c for c in card), card
    assert [c[1:] for c in res["task"]] == [["自动 2 / 3 轮"], [], ["读不到任务详情：坏了"], []]
