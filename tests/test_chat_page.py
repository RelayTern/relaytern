"""群聊页面的聊天软件样式（T-025）：Markdown 渲染器的 XSS 防护和排版、消息气泡、时间分隔、「正在输入」占位气泡。
直接用 node 运行 chat.html 里的函数（假 DOM：只记录元素、属性和文本节点）。"""

from __future__ import annotations

import json
import re
import subprocess

import pytest

from tests.test_chat_images import NODE, PAGE, SCRIPT, TR, js_function

FAKE_DOM = r"""
class FakeEl {
  constructor(tag) {
    Object.assign(this, { tagName: tag.toUpperCase(), children: [], className: "", dataset: {}, title: "",
                          style: { setProperty(k, v) { this[k] = v; } } });
  }
  append(...k) { this.children.push(...k); }
  replaceChildren(...k) { this.children = k; }
  insertBefore(n, ref) { const i = this.children.indexOf(ref); this.children.splice(i < 0 ? this.children.length : i, 0, n); }
  get classList() {
    const e = this;
    return { toggle(c, on) { const s = new Set(e.className.split(" ").filter(Boolean)); (on === undefined ? !s.has(c) : on) ? s.add(c) : s.delete(c);
                             e.className = [...s].join(" "); },
             contains(c) { return e.className.split(" ").includes(c); }, add(c) { this.toggle(c, true); }, remove(c) { this.toggle(c, false); } };
  }
}
const document = { createElement: (tag) => new FakeEl(tag) };
const text = (n) => typeof n === "string" ? n : n.children.map(text).join("");
const dump = (n) => typeof n === "string" ? n : Object.assign({ tag: n.tagName.toLowerCase() },
  n.href !== undefined ? { href: n.href, rel: n.rel, target: n.target } : {}, n.start !== undefined ? { start: n.start } : {},
  n.style.textAlign ? { align: n.style.textAlign } : {}, n.className ? { cls: n.className } : {}, { kids: n.children.map(dump) });
"""

MD_HARNESS = r"""
console.log(JSON.stringify(JSON.parse(process.argv[2]).map((t) => md(t).map(dump))));
"""


def run_js(tmp_path, functions, harness, arg) -> object:
    script = tmp_path / "page.js"
    location = 'const location = { pathname: "/" };\n'  # 页面在根路径下打开：项目前缀（H2）为空
    script.write_text(TR + location + "\n".join(js_function(n) for n in functions) + FAKE_DOM + harness, encoding="utf-8")
    out = subprocess.run([NODE, str(script), json.dumps(arg)], capture_output=True, timeout=60)
    assert out.returncode == 0, out.stderr.decode("utf-8", "replace")
    return json.loads(out.stdout)


def p(*kids):
    return {"tag": "p", "kids": list(kids)}


def walk(node):
    if isinstance(node, str):
        return
    yield node
    for k in node["kids"]:
        yield from walk(k)


def flat(node) -> str:
    return node if isinstance(node, str) else "".join(flat(k) for k in node["kids"])


XSS = [
    "<script>alert(1)</script>",
    '<img src=x onerror="alert(1)">',
    "[点我](javascript:alert(1))",
    "[x](JaVaScRiPt:alert(1)) <javascript:alert(1)> [v](vbscript:msgbox(1)) [d](data:text/html;base64,PHNjcmlwdD4=)",
    '<a href="javascript:alert(1)" onclick="alert(2)">x</a> <iframe src="https://evil.example"></iframe>',
    "![logo](https://example.com/a.png)",
    "**<b onmouseover=alert(1)>粗</b>** `<script>` _<i>斜</i>_",
    "```html\n<script>alert(1)</script>\n<img src=x onerror=alert(1)>\n```",
    "| <script>x</script> | [a](javascript:alert(1)) |\n|---|---|\n| <img src=x onerror=y> | ok |",
    "[a](//evil.example/x) [b](/api/tasks) [c](file:///C:/a) [d](java&#115;cript:alert(1))",
    '[a](https://ok.example/"onmouseover="alert(1)) &lt;script&gt;',
]


@pytest.mark.skipif(NODE is None, reason="需要 node 才能直接运行页面脚本里的函数")
def test_markdown_never_executes_html_or_unsafe_links(tmp_path):
    """XSS：<script>、onerror 属性、javascript: 链接、HTML 标签都只按文字显示；整棵树里只有渲染器自己建的元素，
    链接只有 http / https（rel="noopener noreferrer"），不建 img / script / iframe，不加载任何外部资源。"""
    res = run_js(tmp_path, ("el", "md"), MD_HARNESS, XSS)
    allowed = {"p", "strong", "em", "del", "code", "pre", "a", "ul", "ol", "li", "blockquote", "hr", "div", "table", "thead",
               "tbody", "tr", "th", "td", "h1", "h2", "h3", "h4", "h5", "h6"}
    for src, nodes in zip(XSS, res):
        for n in (x for node in nodes for x in walk(node)):
            assert n["tag"] in allowed, (src, n)
            if n["tag"] == "a":
                assert re.match(r"https?://", n["href"]) and n["rel"] == "noopener noreferrer" and n["target"] == "_blank", (src, n)
    assert res[0] == [p("<script>alert(1)</script>")]
    assert res[1] == [p('<img src=x onerror="alert(1)">')]
    assert res[2] == [p("[点我](javascript:alert(1))")]
    assert res[3] == [p(XSS[3])]
    assert res[4] == [p(XSS[4][:XSS[4].index("https://")], {"tag": "a", "href": "https://evil.example/", "rel": "noopener noreferrer",
                                                               "target": "_blank", "kids": ["https://evil.example"]}, '"></iframe>')]
    assert res[5] == [p("![logo](https://example.com/a.png)")]  # 图片语法不加载图片
    assert res[6] == [p({"tag": "strong", "kids": ["<b onmouseover=alert(1)>粗</b>"]}, " ", {"tag": "code", "kids": ["<script>"]}, " ",
                        {"tag": "em", "kids": ["<i>斜</i>"]})]
    assert res[7] == [{"tag": "pre", "kids": [{"tag": "code", "kids": ["<script>alert(1)</script>\n<img src=x onerror=alert(1)>"]}]}]
    assert res[9] == [p(XSS[9])]  # 相对地址、其他协议、HTML 实体：都按文字显示
    assert res[10] == [p({"tag": "a", "href": "https://ok.example/%22onmouseover=%22alert(1)", "rel": "noopener noreferrer", "target": "_blank",
                          "kids": ["a"]}, " &lt;script&gt;")]  # 引号只是地址的一部分，不会变成属性
    table = res[8][0]
    assert table["cls"] == "tablewrap" and [flat(c) for c in walk(table) if c["tag"] in ("th", "td")] == [
        "<script>x</script>", "[a](javascript:alert(1))", "<img src=x onerror=y>", "ok"]


FORMAT = [
    "第一段\n同一段的第二行\n\n第二段：**粗体** *斜体* _斜体_ ~~删除~~ `a < b` snake_case_name 2*3",
    "- 一\n- 二\n  - 二.1\n  - 二.2\n\n3. 三\n4. 四",
    "| 名称 | 数量 | 说明 |\n|:--|--:|:-:|\n| a | 1 | `x\\|y` |\n| b | 22 |",
    "```python\nprint('x' * 300)\n    缩进保留\n```\n之后的段落",
    "见 [文档](https://example.com/a_(b)?q=1 \"标题\") 和 https://example.com/x.，还有 <https://example.org>",
    "# 标题\n> 引用 **粗**\n> 第二行\n\n---\n\\*不是斜体\\*",
    ">" * 60 + " 很深",
    "未闭合的代码块\n```\ncode",
]


@pytest.mark.skipif(NODE is None, reason="需要 node 才能直接运行页面脚本里的函数")
def test_markdown_formats_paragraphs_lists_code_tables_links(tmp_path):
    res = run_js(tmp_path, ("el", "md"), MD_HARNESS, FORMAT)
    assert res[0] == [p("第一段\n同一段的第二行"),
                      p("第二段：", {"tag": "strong", "kids": ["粗体"]}, " ", {"tag": "em", "kids": ["斜体"]}, " ", {"tag": "em", "kids": ["斜体"]},
                        " ", {"tag": "del", "kids": ["删除"]}, " ", {"tag": "code", "kids": ["a < b"]}, " snake_case_name 2*3")]
    li = lambda *kids: {"tag": "li", "kids": list(kids)}  # noqa: E731
    assert res[1] == [{"tag": "ul", "kids": [li(p("一")), li(p("二"), {"tag": "ul", "kids": [li(p("二.1")), li(p("二.2"))]})]},
                      {"tag": "ol", "start": 3, "kids": [li(p("三")), li(p("四"))]}]
    table = res[2][0]["kids"][0]
    head, body = table["kids"]
    assert [(c.get("align"), flat(c)) for c in head["kids"][0]["kids"]] == [("left", "名称"), ("right", "数量"), ("center", "说明")]
    assert [[flat(c) for c in r["kids"]] for r in body["kids"]] == [["a", "1", "x|y"], ["b", "22", ""]]
    assert body["kids"][0]["kids"][2]["kids"] == [{"tag": "code", "kids": ["x|y"]}]
    assert res[3] == [{"tag": "pre", "kids": [{"tag": "code", "kids": ["print('x' * 300)\n    缩进保留"]}]}, p("之后的段落")]
    link = lambda href, t: {"tag": "a", "href": href, "rel": "noopener noreferrer", "target": "_blank", "kids": [t]}  # noqa: E731
    assert res[4] == [p("见 ", link("https://example.com/a_(b)?q=1", "文档"), " 和 ", link("https://example.com/x", "https://example.com/x"),
                        ".，还有 ", link("https://example.org/", "https://example.org"))]
    assert res[5] == [{"tag": "h1", "kids": ["标题"]},
                      {"tag": "blockquote", "kids": [p("引用 ", {"tag": "strong", "kids": ["粗"]}, "\n第二行")]},
                      {"tag": "hr", "kids": []}, p("*不是斜体*")]
    assert "很深" in flat({"kids": res[6]})  # 嵌套过深：按文字显示，不报错
    assert res[7] == [p("未闭合的代码块"), {"tag": "pre", "kids": [{"tag": "code", "kids": ["code"]}]}]


MESSAGE_FUNCTIONS = ("el", "tint", "md", "baseOf", "local", "q", "who", "avatar", "face", "hhmm", "tok", "dayTime", "timeSep", "picture", "replyQuote",
                     "messageNode", "addMessage", "showFold", "denied", "requested", "requestSay", "gateApprove", "projectCard", "applySearch", "renderTypers")
MESSAGE_HARNESS = r"""
FakeEl.prototype.setAttribute = function (k, v) { this[k] = v; };
const ids = {}, $ = (id) => ids[id] || (ids[id] = Object.assign(new FakeEl("div"), { id, value: "" }));
$("log").append($("typers"));
const SEP_MS = 5 * 60 * 1000, GROUP = "";
let lastTs = 0, byId = new Map(), typersKey = "", replied = null, task = null;
const S = { kind: "project" }, getSelection = () => "", setReply = (m) => (replied = m.id), toTask = (m) => (task = m.id);
const members = { claude: { key: "claude", name: "Claude", color: "#d97757", command: ["claude"] },
                  codex: { key: "codex", name: "Codex", color: "#10a37f", command: ["codex"] } };
const t = (min) => new Date(2026, 0, 1, 10, min).toISOString(), BAD = "<img src=x onerror=alert(1)>";
[{ id: 1, from: "me", text: "@Claude @Codex 你好", mentions: ["claude", "codex"], mode: "relay", images: ["a b.png"], timestamp: t(0) },
 { id: 2, from: "claude", text: "**好的**", rank: 1, model: "vendor/" + BAD, usage: { input_tokens: 1200, output_tokens: 30 }, duration_ms: 2500, reply_to: 1,
   seen_images: ["1-1"], timestamp: t(2) },
 { id: 3, from: "system", text: "安全阀：AI 连续发言 3 条，已暂停 " + BAD, timestamp: t(3) },
 { id: 4, from: "codex", text: BAD, timestamp: t(8) },    // 正好相隔 5 分钟：不分隔
 { id: 5, from: "me", text: "看 " + BAD, reply_to: 1, timestamp: t(14) },
 { id: 6, from: "me", text: "", images: ["1.png", "2.png"], timestamp: t(15) },
 { id: 7, from: BAD, text: "已移除的成员", rank: BAD, seen_images: BAD, timestamp: t(16) }].forEach(addMessage);
const log = $("log").children, cls = (n) => n.className || n.tagName.toLowerCase();
const kids = (n, c) => n.children.find((k) => k.className === c);
const part = (msg, c) => kids(msg.children[1], c);
const msgs = log.filter((n) => /^msg/.test(n.className)), [me, ai, sys, ai2, me2, pics, gone] = msgs;
const out = { order: log.map(cls), avatars: msgs.filter((m) => m !== sys).map((m) => [text(m.children[0]), m.children[0].style["--bg"] || null]) };
out.parts = [me, ai, me2, pics].map((m) => m.children[1].children.map(cls));
out.meta = [me, ai].map((m) => part(m, "mmeta").children.map(text));
out.bubbles = [me, ai, me2].map((m) => part(m, "bubble").children.map(cls));
out.me = text(part(me, "bubble"));
out.who = [me, ai].map((m) => part(m, "who").children.map((k) => [k.className || k.tagName.toLowerCase(), text(k)]));
out.ai = dump(kids(part(ai, "bubble"), "mbody"));
out.more = [me, ai].map((m) => part(m, "more").hidden);  // 没量过行数之前不显示「展开全文」
out.sys = { cls: sys.className, kids: sys.children };
out.ai2 = dump(kids(part(ai2, "bubble"), "mbody"));
out.quote = part(me2, "quote").children.map((k) => k.src || text(k));
out.pics = part(pics, "thumbs").children.map((k) => k.src);
out.gone = { who: part(gone, "who").children.map(text), meta: part(gone, "mmeta").children.map(text) };
out.open = [null, {}].map((hit) => { ai.onclick({ target: { closest: () => hit } }); return ai.className; });  // 点气泡切换；点链接或按钮不切换
for (const name of ["回复", "转为任务"]) part(ai, "mmeta").children.find((k) => text(k) === name).onclick();
out.acts = [replied, task];
$("search").value = "已移除";
msgs.forEach(applySearch);
out.found = msgs.filter((m) => !m.className.includes("hidden")).map((m) => m.dataset.text);
const claude = { member: "claude", name: "Claude", phase: "reply" };
out.typers = [renderTypers([claude, { member: "codex", name: "Codex", phase: "summary" }]), renderTypers([claude])];
out.typing = $("typers").children.map((n) => [text(n.children[0]), text(part(n, "who")), part(n, "bubble").children[0].children.length]);
out.typers.push(renderTypers([]), $("typers").children.length, log.at(-1) === $("typers"));
const at = (days) => { const d = new Date(); d.setHours(9, 5, 0, 0); d.setDate(d.getDate() - days); return d; };
out.day = [0, 1].map((n) => dayTime(at(n).getTime())).concat(dayTime(new Date(2020, 11, 5, 21, 40).getTime()));
$("search").value = "";
out.actions = ["project", "general"].map((kind, i) => {
  S.kind = kind;
  // 即使消息带有审批数据，通用群也不显示任何 Nexus 操作。
  addMessage({ id: 8 + i, from: "codex", text: "新建项目", timestamp: t(17),
    proposal: { name: "demo", path: "/work/demo", template: "default", steps: ["登记"] } });
  const row = log.at(-2);
  return { buttons: part(row, "mmeta").children.filter(k => k.tagName === "BUTTON").map(text),
           card: !!part(row, "proposal") };
});
out.checks = ["project", "project", "general"].map((kind, i) => {
  S.kind = kind;
  addMessage({ id: 10 + i, from: "codex", text: "方案", timestamp: t(18),
    plan_check: i ? { ok: false, error: BAD } : { ok: true, count: 2 } });
  const row = log.at(-2), check = part(row, "plan-check") || part(row, "plan-check invalid");
  return check ? check.children.map(text) : null;
});
S.kind = "project";  // 专用密钥（T-135）：它代发的消息写它的名字；没有「新建项目」授权时批准按钮是「请本人处理」，授权以后可以点
const ASKS = [];
addMessage({ id: 20, from: "me", via: "Jarvis" + BAD, text: "代发", timestamp: t(19) });
out.via = part(log.at(-2), "who").children.map(text);
const proposal = { name: "demo", path: "/work/demo", template: "default", steps: ["登记"] };
out.approve = [null, { name: "Jarvis", grants: [] }, { name: "Jarvis", grants: ["project"] }].map((me, i) => {
  S.me = me;
  const button = projectCard({ id: 30 + i, proposal }).children.at(-1);
  return [text(button) || button.textContent, button.disabled];
});
console.log(JSON.stringify(out));
"""


@pytest.mark.skipif(NODE is None, reason="需要 node 才能直接运行页面脚本里的函数")
def test_messages_render_as_chat_bubbles(tmp_path):
    """头像 + 消息头 + 正文：名字、时间、用时、看图数、并行名次和并行 / 接力都写在消息头；引用在正文上方；编号、token 和操作按钮在浮动的 mmeta 里；
    相隔超过 5 分钟才有时间分隔；系统消息单独一类；「正在输入」占位气泡只给正在回复（不是整理摘要）的成员，始终在最后。"""
    tables = "\n".join(re.search(rf"^const {n} = .*$", SCRIPT, re.M).group() for n in ("AVATAR", "FACE"))
    res = run_js(tmp_path, MESSAGE_FUNCTIONS, tables + MESSAGE_HARNESS, [])
    bad = "<img src=x onerror=alert(1)>"
    assert res["order"] == ["tsep", "msg me", "msg ai", "msg system", "msg ai", "tsep", "msg me", "msg me", "msg ai", "div"]
    assert res["avatars"] == [["我", None], ["CL", "var(--claude-bg)"], ["CX", "var(--codex-bg)"], ["我", None], ["我", None], ["<I", None]]
    assert res["parts"] == [["who", "thumbs", "bubble", "more", "mmeta"], ["who", "bubble", "more", "mmeta"],
                            ["who", "quote", "bubble", "more", "mmeta"], ["who", "thumbs", "mmeta"]]  # 只有我的回复带引用
    assert res["meta"] == [["#1", "回复", "转为任务", "导入为任务"], ["#2", "↩ #1", "1.2k/30 tokens", "回复", "转为任务", "导入为任务"]]
    assert res["bubbles"] == [["mbody"]] * 3 and res["more"] == [True, True]
    assert res["me"] == "@Claude @Codex 你好"
    assert res["who"] == [[["b", "我"], ["btime", "10:00"], ["span", "接力"]],
                          [["b", "Claude"], ["btime", "10:02"], ["dur", "vendor/" + bad], ["dur", "2.5 秒"],  # 模型名（T-143）
                           ["dur", "看了 1 张图"],  # 这次实际收到的图片张数（T-029）
                           ["span", "并行 · 第 1 个完成"]]]
    assert res["ai"] == {"tag": "div", "cls": "mbody", "kids": [p({"tag": "strong", "kids": ["好的"]})]}
    assert res["sys"] == {"cls": "msg system", "kids": ["安全阀：AI 连续发言 3 条，已暂停 " + bad]}
    assert res["ai2"] == {"tag": "div", "cls": "mbody", "kids": [p(bad)]}
    assert res["quote"] == ["/api/chat/files/1/a%20b.png", "回复 #1 · 我：[图片] @Claude @Codex 你好"]
    assert res["pics"] == ["/api/chat/files/6/1.png", "/api/chat/files/6/2.png"]
    assert res["gone"] == {"who": [bad, "10:16"], "meta": ["#7", "回复", "转为任务", "导入为任务"]}  # 历史记录里的未知成员名、非整数名次
    assert res["open"] == ["msg ai open", "msg ai open"] and res["acts"] == [2, 2]
    assert res["found"] == ["已移除的成员"]
    assert res["typers"] == [True, False, True, 0, True]  # 列表没变：不重画
    assert res["typing"] == [["CL", "Claude · 正在输入", 3]]
    assert res["day"] == ["今天 09:05", "昨天 09:05", "2020年12月5日 21:40"]
    assert res["actions"] == [{"buttons": ["回复", "转为任务", "导入为任务"], "card": True},
                              {"buttons": ["回复"], "card": False}]
    assert res["checks"] == [["✓ 可导入 2 项", "预览并导入"], ["✗ " + bad], None]
    assert res["via"] == ["Jarvis" + bad, "代你发送", "10:19"]
    assert res["approve"] == [["批准创建", False], ["批准创建 · 请本人处理", False], ["批准创建", False]]


REPLY_HARNESS = r"""
const ids = {}, $ = (id) => ids[id] || (ids[id] = Object.assign(new FakeEl("div"), { id, focus() {} }));
let replyTo = null;
const members = { codex: { key: "codex", name: "Codex", color: "" } };
console.log(JSON.stringify(JSON.parse(process.argv[2]).map((m) => {
  setReply(m);
  return [replyTo, $("replybar").style.display, $("replyimg").textContent, $("replyimg").style.display];
})));
"""


@pytest.mark.skipif(NODE is None, reason="需要 node 才能直接运行页面脚本里的函数")
def test_reply_to_image_message_shows_hint(tmp_path):
    """T-029：回复人发的带图消息时，输入框上方提示「这条消息会把 #41 的图片一起发给被 @ 的成员」；回复不带图的消息、
    AI 的消息（历史里伪造了 images 也一样）或取消回复时不提示。"""
    msgs = [{"id": 41, "from": "me", "text": "截图", "images": ["a.png"]}, {"id": 42, "from": "me", "text": "无图"},
            {"id": 43, "from": "codex", "text": "伪造", "images": ["a.png"]}, {"id": 44, "from": "me", "images": "a.png"}, None]
    res = run_js(tmp_path, ("who", "setReply", "hasPics", "sayReply"), REPLY_HARNESS, msgs)
    hint = "这条消息会把 #41 的图片一起发给被 @ 的成员"
    assert res == [[41, "block", hint, "block"], [42, "block", "", "none"], [43, "block", "", "none"], [44, "block", "", "none"],
                   [None, "none", "", "none"]]
    assert '<div id="replyimg"></div>' in PAGE


FACE_HARNESS = r"""
const GROUP = "g 1";
const replaced = [];
FakeEl.prototype.replaceWith = function (e) { replaced.push(text(e)); };
const m = { key: "cla/ude", name: "Claude", color: "#d97757", command: ["claude"], avatar: "png" };
const img = face(m), none = face({ ...m, avatar: "" });
const out = { img: [img.tagName, img.className, img.src], none: [none.tagName, text(none)] };
const loaded = (type, w, h) => {  // 图片加载完成后的类名
  const i = face({ ...m, avatar: type });
  Object.assign(i, { naturalWidth: w, naturalHeight: h });
  if (i.onload) i.onload();
  return i.className;
};
out.small = [["png", 16, 16], ["webp", 64, 64], ["png", 64, 65], ["png", 300, 32]].map((a) => loaded(...a));
out.smooth = [["png", 65, 65], ["jpg", 600, 400], ["svg", 24, 24], ["svg", 600, 600]].map((a) => loaded(...a));
img.onerror();  // 图片加载失败：原地换成字母，之后的消息不再请求
const next = face(m);
console.log(JSON.stringify({ ...out, replaced, next: [next.tagName, text(next)] }));
"""


@pytest.mark.skipif(NODE is None, reason="需要 node 才能直接运行页面脚本里的函数")
def test_avatar_image_falls_back_to_letters(tmp_path):
    """服务端标记有头像时显示图片（地址里只有成员 key，没有文件名）；没有标记或加载失败时显示字母。
    加载完成后，原图宽或高不超过 64px 的位图才按像素放大；更大的位图和 SVG 平滑缩放。"""
    tables = "\n".join(re.search(rf"^const {n} = .*$", SCRIPT, re.M).group() for n in ("AVATAR", "FACE"))
    res = run_js(tmp_path, ("el", "tint", "baseOf", "local", "q", "avatar", "face"), tables + FACE_HARNESS, [])
    assert res["img"] == ["IMG", "avatar", "/api/chat/avatars/cla%2Fude?group=g%201"]  # 加载完成前不加像素放大
    assert res["small"] == ["avatar bitmap"] * 4 and res["smooth"] == ["avatar"] * 4
    assert res["none"] == ["DIV", "CL"] and res["replaced"] == ["CL"] and res["next"] == ["DIV", "CL"]
    assert re.findall(r"^  (.*?) \{ image-rendering: pixelated; \}", PAGE, re.M) == [".msg img.avatar.bitmap"]


@pytest.mark.skipif(NODE is None, reason="需要 node 才能直接运行页面脚本里的函数")
def test_project_card_and_import_confirmation(tmp_path):
    result = run_js(tmp_path, ("el", "denied", "requestSay", "gateApprove", "projectCard", "planImplementer", "planImportBody", "syncReview", "previewPlan"), r"""
const ids = {}, $ = id => ids[id] ||= new FakeEl("div"), S = {group:"main"}, calls = [];
const d = $("plan-dialog"), showInfo = () => {};
d.showModal = () => d.open = true;
d.close = () => d.open = false;
const api = async (url, body) => {
  calls.push([url, body]);
  return {token:"preview", result:"成功", project:"demo", ids:{T1:"T-001"},
          tasks:[{key:"T1", title:"<img>", scope:"前端", acceptance:"可见", dependencies:["T2"]}]};
};
(async () => {
  const msg = {id:1, proposal:{name:"<demo>", path:"/work/demo", steps:["登记"], template:"default", token:"card"}};
  const card = projectCard(msg);
  const title = text(card);
  const before = calls.length;
  await card.children.at(-1).onclick();
  await previewPlan(msg);
  const preview = text($("plan-body"));
  $("plan-cancel").onclick();
  const afterCancel = calls.length;
  await previewPlan(msg);
  await $("plan-ok").onclick();
  console.log(JSON.stringify({title, before, preview, afterCancel, calls, open:d.open}));
})();
""", [])
    assert "<demo>" in result["title"] and "/work/demo" in result["title"] and "登记" in result["title"]
    assert "<img>" in result["preview"] and "等待 T2" in result["preview"]
    assert result["before"] == 0 and result["afterCancel"] == 2 and not result["open"]
    assert result["calls"] == [
        ["/api/chat/messages/1/create_project", {"confirmed": True, "token": "card"}],
        ["/api/chat/messages/1/plan", None], ["/api/chat/messages/1/plan", None],
        ["/api/chat/messages/1/import", {"confirmed": True, "token": "preview", "implementer": "claude", "auto_start": False}],
    ]


REQUEST_FUNCTIONS = ("el", "baseOf", "local", "isSession", "denied", "requested", "requestSay", "showAsks", "loadAsks", "requestOwner", "renderMe", "gateApprove",
                     "projectCard", "groupItem", "renderGroups")
REQUEST_HARNESS = r"""
const ids = {}, $ = (id) => ids[id] ||= new FakeEl("div"), calls = [], opened = [], errors = [];
let ASKS = [], askTurn = 0, groupsKey = "", answer = null;
const S = { group: "main", main: "main", project: "demo", groups: [{ id: "main", name: "main", kind: "project" }, { id: "s1", name: "讨论", kind: "project" }] };
const showInfo = () => {}, showError = (m) => errors.push(m), askDelete = (g) => opened.push(g.id);
const api = async (...args) => { calls.push(args); if (!answer) throw Error("任务库写不了"); return answer; };
location.port = "8765";
let card;
document.querySelectorAll = () => [card.children.at(-1)];
const row = (action) => ({ id: 1, via: "Jarvis", action, task: null });
const look = () => { const del = $("project-list").children[1].children[1], b = [card.children.at(-1), del, $("delgroup")]; return b.map((x) => [x.textContent || text(x), !!x.disabled]); };
(async () => {
  const out = {};
  const draw = (me) => { S.me = me; ASKS = []; groupsKey = ""; card = projectCard({ id: 7, proposal: { name: "demo", path: "/w", template: "default", steps: [], token: "t" } }); renderGroups(); renderMe(); };
  draw(null);
  out.owner = look();
  draw({ name: "Jarvis", grants: ["project", "sessions"] });
  out.granted = look();
  $("project-list").children[1].children[1].onclick();
  answer = { result: "成功" };
  await card.children.at(-1).onclick();
  out.grantedCalls = [calls.splice(0), opened.splice(0)];
  draw({ name: "Jarvis", grants: [] });
  out.locked = look();
  answer = null;
  await card.children.at(-1).onclick();
  out.failed = [look(), errors.at(-1)];
  calls.length = 0;
  answer = { asks: [row("project"), { ...row("sessions"), via: "另一个" }] };
  await card.children.at(-1).onclick();
  out.project = look();
  answer = { asks: [row("project"), row("sessions")] };
  await $("project-list").children[1].children[1].onclick();
  out.sessions = look();
  out.calls = [calls.splice(0), opened];
  answer = { asks: [] };  // 本人处理或忽略以后重新读取
  await loadAsks();
  out.again = [look(), calls];
  console.log(JSON.stringify(out));
})();
"""


@pytest.mark.skipif(NODE is None, reason="需要 node 才能直接运行页面脚本里的函数")
def test_buttons_without_a_grant_only_leave_a_request(tmp_path):
    """T-139：群聊页的新建项目、删除会话没有授权时是「请本人处理」，点了只发 POST /api/asks，不创建、不弹删除确认框；
    留过的写「已请本人处理」。本人和有授权的密钥看到的、点下去做的都和以前一样。"""
    res = run_js(tmp_path, REQUEST_FUNCTIONS, REQUEST_HARNESS, [])
    names = ["批准创建", "删除", "删除群"]

    def say(*states):  # 每个按钮：""、请本人处理、已请本人处理（停用）
        return [[f"{n} · {s}" if s else n, s.startswith("已")] for n, s in zip(names, states)]

    ask, asked = "请本人处理", "已请本人处理"
    assert res["owner"] == res["granted"] == say("", "", "")
    assert res["grantedCalls"] == [[["/api/chat/messages/7/create_project", {"confirmed": True, "token": "t"}]], ["s1"]]
    assert res["locked"] == say(ask, ask, ask)
    assert res["failed"] == [say(ask, ask, ask), "没有留下「等你确认」：任务库写不了"]
    assert res["project"] == say(asked, ask, ask)  # 别的密钥留的不算
    assert res["sessions"] == say(asked, asked, asked)
    assert res["calls"] == [[["/api/asks", {"action": "project"}], ["/api/asks", {"action": "sessions"}]], []]
    assert res["again"] == [say(ask, ask, ask), [["/api/state"]]]
    click = re.search(r'^\$\("delgroup"\)\.onclick = .*$', SCRIPT, re.M).group()
    assert 'denied("sessions") ? requestOwner("sessions") : askDelete(' in click


@pytest.mark.skipif(NODE is None, reason="需要 node 才能直接运行页面脚本里的函数")
def test_import_dialog_preselects_implementer_and_leaves_auto_start_unchecked(tmp_path):
    """H6b：实现方默认取方案里一致的建议实现者，否则 Claude；「导入后自动开工」默认不勾，人勾选后才随请求发出。"""
    result = run_js(tmp_path, ("el", "planImplementer", "planImportBody", "syncReview", "previewPlan"), r"""
const ids = {}, $ = id => ids[id] ||= new FakeEl("div"), S = {group:"main"}, calls = [];
const d = $("plan-dialog"), showInfo = (t) => calls.push(["info", t]);
d.showModal = () => d.open = true;
d.close = () => d.open = false;
let tasks = [];
const api = async (url, body) => { calls.push([url, body]); return {token:"t", project:"demo", ids:{T1:"T-001"}, tasks}; };
const pick = (names) => planImplementer(names.map((implementer) => ({implementer})));
(async () => {
  const picks = [pick(["codex", "codex"]), pick(["claude"]), pick(["codex", "claude"]), pick(["codex", null]), pick([null]), pick(["agy"])];
  tasks = [{key:"T1", title:"a", scope:"s", acceptance:"c", dependencies:[], implementer:"codex"}];
  $("plan-auto").checked = true;  // 上次勾过：重新打开对话框时恢复为不勾
  await previewPlan({id: 7});
  const shown = [$("plan-impl").value, $("plan-auto").checked, $("plan-options").hidden];
  await $("plan-ok").onclick();
  await previewPlan({id: 8});
  $("plan-auto").checked = true;
  await $("plan-ok").onclick();
  console.log(JSON.stringify({picks, shown, calls: calls.filter(([u]) => u.endsWith("/import") || u === "info")}));
})();
""", [])
    assert result["picks"] == ["codex", "claude", "claude", "claude", "claude", "claude"]
    assert result["shown"] == ["codex", False, False]
    assert result["calls"] == [
        ["/api/chat/messages/7/import", {"confirmed": True, "token": "t", "implementer": "codex", "auto_start": False}],
        ["info", "已导入 T1 → T-001"],
        ["/api/chat/messages/8/import", {"confirmed": True, "token": "t", "implementer": "codex", "auto_start": True}],
        ["info", "已导入 T1 → T-001，等待 Codex 自动开工"],
    ]
    dialog = PAGE[PAGE.index('<dialog id="plan-dialog"'):]
    dialog = dialog[:dialog.index("</dialog>")]
    select = dialog[dialog.index('<select id="plan-impl">'):dialog.index("</select>")]
    assert re.findall(r'<option value="([^"]*)">([^<]*)</option>', select) == [("claude", "Claude"), ("codex", "Codex")]
    box = re.search(r'<input [^>]*id="plan-auto"[^>]*>', dialog).group(0)
    assert 'type="checkbox"' in box and "checked" not in box and "导入后自动开工" in dialog


def test_message_details_are_hidden_until_hover_or_open():
    """编号、用量和操作按钮浮在消息右上角，不占位置；默认看不见也点不到，悬停、点开或键盘聚焦时才出现；用时和看图数直接显示。代码块可以横向滚动。"""
    css = PAGE[PAGE.index("<style>"):PAGE.index("</style>")]
    bar = re.search(r"^  \.mmeta \{(.*?)\}", css, re.S | re.M).group(1)
    assert "position: absolute" in bar and "right: 8px" in bar and "opacity: 0; pointer-events: none" in bar and "display: none" not in bar
    assert (".msg:hover .mmeta, .msg.open .mmeta, .msg:focus-visible .mmeta, .mmeta:focus-within"
            " { opacity: 1; pointer-events: auto; }") in css
    assert not re.search(r"\.dur\b[^{]*\{[^}]*display: none", css)
    pre = re.search(r"\.mbody pre \{(.*?)\}", css, re.S).group(1)
    assert "overflow-x: auto" in pre and "white-space: pre;" in pre
    assert re.search(r"\.mbody h2,[^{]*\{[^}]*color: inherit", css)  # .panel h2 是浅色字，白气泡里的标题不能沿用


def test_page_loads_no_external_resources():
    """页面不加载任何外部资源：没有外链脚本、样式、字体和图片；标签图标写在页面里（T-148）。"""
    assert not re.search(r"""(src|href)\s*=\s*["']?(https?:)?//|url\(\s*["']?(https?:)?//|@import|<link\b(?! rel="icon" type="image/svg\+xml" href="data:)""", PAGE, re.I)

@pytest.mark.skipif(NODE is None, reason="需要 node")
def test_create_dialog_cancel_and_assignments(tmp_path):
    assert "prompt(" not in PAGE
    assert PAGE.count('value="agy" disabled>Antigravity（后台只读命令待修复）') == 2
    result = run_js(tmp_path, ("syncReview", "createDialog", "toTask", "newGroup", "local", "baseOf"), r"""
const ids = {}, calls = [], $ = id => ids[id] ||= new FakeEl("div");
const S = {kind:"project", project:"demo"}, who = () => ({name:"小明"});
const showInfo = () => {}, showError = () => {};
const api = async (url, body) => { calls.push([url, body]); return {key:"T-001", id:"g-1"}; };
const d = $("create-dialog"), submit = () => $("create-form").onsubmit({preventDefault(){}});
d.showModal = () => d.open = true;
d.close = () => d.open = false;
$("create-title").focus = () => {};
$("create-reviewer").append(...["auto","claude","codex","agy"].map(value => ({value})));
(async () => {
  const m = {text:"@Claude 任务标题",id:5};
  toTask(m);
  const initial = [$("create-title").value,$("create-spec").value];
  $("create-cancel").onclick();
  await submit();
  newGroup("general","群名");
  $("create-cancel").onclick();
  await submit();
  const cancelled = calls.length;
  toTask(m);
  $("create-title").value = "手动标题";
  $("create-spec").value = "新规格";
  $("create-impl").value = "codex";
  $("create-impl").onchange();
  const disabled = $("create-reviewer").children.map(o => o.disabled);
  $("create-reviewer").value = "claude";
  $("create-auto").checked = true;
  await submit();
  newGroup("general","群名");
  $("create-title").value = "讨论";
  await submit();
  console.log(JSON.stringify({initial,cancelled,disabled,calls,href:location.href}));
})();
""", [])
    assert result["initial"][0] == "任务标题" and "小明" in result["initial"][1]
    assert result["cancelled"] == 0 and result["disabled"] == [False, False, True, True]
    assert result["calls"] == [
        ["/api/auto/tasks", {"title": "手动标题", "spec": "新规格", "implementer": "codex", "reviewer": "claude", "auto_start": True}],
        ["/api/chat/groups", {"name": "讨论", "kind": "general"}],
    ]
    assert result["href"] == "/chat?group=g-1"


@pytest.mark.skipif(NODE is None, reason="需要 node")
def test_plan_custom_review_before_dispatch_and_partial_failure(tmp_path):
    result = run_js(tmp_path, ("el", "planImplementer", "planImportBody", "syncReview", "previewPlan"), r"""
const ids = {}, $ = id => ids[id] ||= new FakeEl("div"), S = {group:"main"}, calls = [];
const d = $("plan-dialog");
d.showModal = () => d.open = true;
d.close = () => d.open = false;
const api = async (url, body) => {
  calls.push([url, body]);
  if (url.includes("T-001")) throw Error("保存失败");
  return {token:"t", project:"demo", ids:{T1:"T-001",T2:"T-002"}, tasks:[]};
};
(async () => {
  await previewPlan({id: 8});
  $("plan-reviewer").value = "codex";
  $("plan-auto").checked = true;
  await $("plan-ok").onclick();
  console.log(JSON.stringify({calls, error:$("plan-error").textContent, open:d.open, disabled:$("plan-ok").disabled}));
})();
""", [])
    assert result["calls"][1][1]["auto_start"] is False
    assert result["calls"][2:] == [
        [f"/api/auto/tasks/T-00{i}/start", {"reviewer": "codex", "implementer": "claude", "auto_start": True}] for i in (1, 2)]
    assert result["open"] and result["disabled"] and "T-001：保存失败" in result["error"]
