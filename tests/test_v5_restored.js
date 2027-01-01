// node --test tests/test_v5_restored.js
// T-082：功能对照表里以前只在群聊页或旧看板才有的 10 项，现在在新版工作台里能看到、能操作：
// L18 新建通用群、L19 删除通用群、L21 项目行悬停提示、L22 创建于、Q16 最后活动、Q18 写入锁、Q19 和 G30 独立评审、C51 用量说明、C52 本群信息。
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const vm = require("node:vm");
const { html, chat, chatTr, page, styles } = require("./v5_dom");

const MAIN = { id: "main", name: "main", kind: "project" };
const S1 = { id: "s1", name: "接口设计", kind: "project", created_at: "2026-12-17T00:00:00+00:00" };
const G1 = { id: "g-1", name: "周末读书", kind: "general", created_at: "2026-12-14T12:00:00+00:00" };
const G2 = { id: "g-2", name: "<b>英语</b>", kind: "general", created_at: "2026-12-15T12:00:00+00:00" };
const members = ["claude", "codex", "agy"].map((key) => ({ key, name: key, image: "arg" }));

function find(node, match) {
  return typeof node === "string" ? [] : (match(node) ? [node] : []).concat(Array.from(node.children).flatMap((n) => find(n, match)));
}
const byClass = (node, name) => find(node, (n) => String(n.className || "").split(" ").includes(name));

function chatState(group, groups = [MAIN, S1, G1, G2], extra = {}) {  // 总入口的 /api/chat/state：general 为 true
  return { project: "cgm", group, main: "main", general: true, kind: groups.find((g) => g.id === group).kind, groups, members, max: 3,
    workdir: `D:\\NexusData\\chat-general\\${group}`, attachments: `D:\\NexusData\\chat-attachments\\general\\${group}`, ...extra };
}

async function open(group = "main", groups, extra, pathname) {
  const ui = page("", undefined, true, undefined, pathname);
  ui.reply(chatState(group, groups, extra));
  await ui.loadChat(group);
  const b = ui.boxes, shared = b["general-groups"];
  return { ...ui, b, shared, rows: () => byClass(shared, "sess-row"), named: (label) => ui.buttons(shared).find((x) => ui.text(x) === label),
    info: () => ui.text(b["group-info"]) };
}

const NEW = "+ 新建通用群";

// ---------- 左栏 ----------

test("L18 新建通用群：入口在左栏「通用群」最后一行，填名称后用现有接口创建并切过去", async () => {
  const ui = await open(), { b } = ui;
  const list = ui.buttons(ui.shared);
  assert.equal(ui.text(list.at(-1)), NEW);
  list.at(-1).click();
  assert.ok(b["session-dialog"].open);
  assert.equal(ui.text(b["session-title"]), "新建通用群");
  assert.match(ui.text(b["session-hint"]), /空的专用目录里运行，不读取任何项目文件/);
  assert.match(html, /<label for="session-name">名称（1–30 个字）<\/label>\s*<input id="session-name" maxlength="30"/);
  assert.equal(b["session-ok"].disabled, true);  // 没填名称
  b["session-name"].value = "周末读书";
  b["session-name"].oninput();

  ui.reply({ error: "已有同名的群或会话「周末读书」（id=g-1），请换个名字。" }, 400);
  await b["session-ok"].click();
  assert.deepEqual(ui.calls.at(-1), ["POST", "/api/chat/groups", { name: "周末读书", kind: "general" }]);
  assert.ok(b["session-dialog"].open);  // 失败：确认框不关，写明原因
  assert.match(ui.text(b["session-error"]), /^新建通用群失败：已有同名/);

  const made = { id: "g-3", name: "周末读书", kind: "general", created_at: G1.created_at };
  ui.reply(made);
  ui.reply(chatState("g-3", [MAIN, made]));
  await b["session-ok"].click();
  assert.ok(!b["session-dialog"].open);
  assert.equal(b.chat.src, "/chat?embed=1&group=g-3&theme=dark");
  assert.ok(!b["group-info"].hidden);
  assert.equal(ui.text(b.toast), "已新建通用群「周末读书」");

  b["new-session"].click();  // 同一个确认框再用来新建会话：标题、说明和类型都换回来
  assert.equal(ui.text(b["session-title"]), "新建会话");
  assert.match(ui.text(b["session-hint"]), /^在本项目里另开一个会话/);
  assert.equal(b["session-name"].value, "");
  b["session-name"].value = "话题";
  b["session-name"].oninput();
  ui.reply({ error: "x" }, 400);
  await b["session-ok"].click();
  assert.deepEqual(ui.calls.at(-1)[2], { name: "话题", kind: "project" });
});

test("L18 还没有通用群时也能新建；群聊读取失败时没有入口", async () => {
  const ui = await open("main", [MAIN]);
  assert.equal(ui.text(ui.shared), "暂无" + NEW);
  ui.reply({ error: "群聊没有启动" }, 500);
  await ui.loadChat("");
  assert.equal(ui.text(ui.shared), "群聊没有启动");
});

test("L19 删除通用群：入口在每个通用群右侧，先确认，取消不发请求，删的是当前群就回到项目群", async () => {
  const ui = await open("g-1"), { b } = ui, del = (i) => ui.rows()[i].children[1];
  assert.deepEqual(ui.rows().map((r) => ui.text(r.children[0])), ["周末读书", "<b>英语</b>"]);
  assert.equal(del(0)["aria-label"], "删除通用群「周末读书」");
  const before = ui.calls.length;
  del(0).click();
  assert.ok(b["sessdel-dialog"].open);
  assert.deepEqual(["sessdel-title", "sessdel-kind", "sessdel-name", "sessdel-warn"].map((id) => ui.text(b[id])),
    ["删除通用群", "通用群", "周末读书", "聊天记录和图片将被永久删除，无法恢复。"]);
  b["sessdel-cancel"].click();
  assert.ok(!b["sessdel-dialog"].open);
  assert.equal(ui.calls.length, before);

  del(0).click();
  ui.reply({ error: "删除群的文件失败" }, 400);
  await b["sessdel-ok"].click();
  assert.deepEqual(ui.calls.at(-1), ["DELETE", "/api/chat/groups?group=g-1", undefined]);
  assert.ok(b["sessdel-dialog"].open);
  assert.equal(ui.text(b["sessdel-error"]), "删除通用群失败：删除群的文件失败");
  ui.reply({ ok: true });
  ui.reply(chatState("main", [MAIN, S1, G2]));
  await b["sessdel-ok"].click();
  assert.equal(b.chat.src, "/chat?embed=1&group=main&theme=dark");
  assert.deepEqual(ui.rows().map((r) => ui.text(r.children[0])), ["<b>英语</b>"]);
  assert.equal(ui.text(b.toast), "已删除通用群「周末读书」");

  byClass(b.sessions, "sess-del")[0].click();  // 同一个确认框再用来删除会话：文字换回来
  assert.deepEqual(["sessdel-title", "sessdel-kind", "sessdel-name", "sessdel-warn"].map((id) => ui.text(b[id])),
    ["删除会话", "会话", "接口设计", "聊天记录和附件会一起删除，无法恢复。"]);
});

test("项目群 main 不能删除；子项目看板和独立看板里没有新建和删除通用群", async () => {
  const hub = await open();
  assert.equal(hub.b.sessions.children[0].tagName, "BUTTON");  // main 只有切换按钮，右侧没有删除
  hub.run(`askDeleteSession(${JSON.stringify(MAIN)})`);
  assert.ok(!hub.b["sessdel-dialog"].open);
  // 子项目看板：接口的 general 是 false；就算返回了 true，只要在 /p/<名称>/ 下也不出现
  for (const general of [false, true]) {
    const sub = await open("main", [MAIN, S1], { general }, "/p/demo-a/");
    assert.equal(sub.text(sub.shared), "通用群在总入口");
    sub.run('askNewSession("general")');
    sub.run(`askDeleteSession(${JSON.stringify(G1)})`);
    assert.ok(!sub.b["session-dialog"].open && !sub.b["sessdel-dialog"].open);
  }
  const alone = await open("main", [MAIN], { general: false });  // 不是总入口的独立看板
  assert.equal(alone.text(alone.shared), "暂无");
});

test("L21 项目行悬停显示端口、在途任务、已完成数；其他项目读到任务后补上，没返回的不写", async () => {
  const ui = page("", undefined, false), b = ui.boxes, list = () => Array.from(b["hub-list"].children).map((a) => a.title);
  ui.location.port = "8765";
  const done = (id) => ({ id, key: "T-00" + id, title: "完成", status: "done" });
  const flight = { id: 5, key: "T-005", title: "在做", status: "reviewing", owner: "codex" };
  ui.renderState({ project_name: "cgm", tasks: [done(1), done(2), flight], in_flight: flight, agents: [] });
  assert.equal(b["proj-link"].title, "端口 8765 · 在途 T-005 · Codex 评审中 · 2 个已完成");  // 没有项目列表的独立看板也有

  const projects = ["shop", "slow", "bad"].map((name) => ({ name, status: "running", label: "运行中", reason: "" }))
    .concat({ name: "off", status: "stopped", label: "已停止", reason: "已退出" });
  ui.run(`H = ${JSON.stringify({ hub: { name: "cgm" }, projects })}; renderLeft()`);
  const own = "运行中 · 端口 8765 · 在途 T-005 · Codex 评审中 · 2 个已完成";
  assert.deepEqual(list(), [own, "运行中", "运行中", "运行中", "已停止：已退出"]);  // 其他项目的任务还没读到：不写

  const first = b["hub-list"].children[1];
  ui.reply({ tasks: [done(1)], in_flight: null });  // shop
  ui.reply({ tasks: {} });
  ui.reply({ tasks: [{ ...flight, status: "approve", owner: null }], in_flight: { ...flight, status: "approve", owner: null } });  // slow
  ui.reply({ tasks: {} });
  ui.reply({ error: "没有回应" }, 503);  // bad
  ui.reply({ tasks: {} });
  await ui.run("loadAttention()");
  assert.deepEqual(list(), [own, "运行中 · 没有在途任务 · 1 个已完成", "运行中 · 在途 T-005 · 待人工确认 · 0 个已完成", "运行中", "已停止：已退出"]);
  assert.equal(b["hub-list"].children[1], first);  // 只换提示，不重建链接
  assert.doesNotMatch(html.match(/id="proj-link"[\s\S]*?<\/a>/)[0], /title=/);  // 里面的状态点没有自己的提示，不会挡住整行的
  assert.ok(Array.from(b["hub-list"].children).every((a) => find(a, (n) => n !== a && n.title).length === 0));

  ui.run("S = null; renderLeft()");
  assert.equal(b["proj-link"].title, "端口 8765");
});

// ---------- 通用群右栏 ----------

function sent(ui, data, from = '$("chat").contentWindow') {
  ui.run(`$("chat").contentWindow ||= {}; window.onmessage({ source: ${from}, origin: location.origin, data: ${JSON.stringify(data)} })`);
}

test("L22 C52 通用群右栏的「本群信息」：目录、图片存放、回复方式、工具、创建日期；回复方式跟着群聊页变", async () => {
  const ui = await open("g-1"), { b } = ui;
  assert.ok(!b["group-info"].hidden && b["project-info"].hidden);
  const list = () => { const [dl] = byClass(b["group-info"], "ginfo"), kids = Array.from(dl.children, ui.text); return Object.fromEntries(kids.flatMap((k, i) => i % 2 ? [] : [[k, kids[i + 1]]])); };
  const base = { "工作目录": "D:\\NexusData\\chat-general\\g-1（空目录）", "图片存放": "D:\\NexusData\\chat-attachments\\general\\g-1",
    "回复方式": "安全阀 3 条", "RelayTern 工具": "只读", "创建于": "2026-12-14" };
  assert.deepEqual(list(), base);  // 群聊页还没告知并行还是接力：不猜
  sent(ui, { type: "nexus-mode", group: "g-1", mode: "relay" });
  assert.equal(list()["回复方式"], "接力 · 安全阀 3 条");
  sent(ui, { type: "nexus-mode", group: "g-1", mode: "parallel" });
  assert.equal(list()["回复方式"], "并行 · 安全阀 3 条");
  sent(ui, { type: "nexus-mode", group: "g-2", mode: "relay" });  // 别的群、别的窗口发来的不算
  sent(ui, { type: "nexus-mode", group: "g-1", mode: "relay" }, "{}");
  assert.equal(list()["回复方式"], "并行 · 安全阀 3 条");

  ui.reply(chatState("g-2", undefined, { workdir: undefined, attachments: undefined, max: undefined, groups: [MAIN, { ...G2, created_at: undefined }] }));
  await ui.loadChat("g-2");  // 接口没有返回的整行不显示；换群后不沿用上一个群的回复方式
  assert.deepEqual(list(), { "RelayTern 工具": "只读" });
  assert.doesNotMatch(ui.info(), /undefined|null|NaN/);
  ui.reply(chatState("main"));
  await ui.loadChat("main");
  assert.ok(b["group-info"].hidden && !b["project-info"].hidden);
});

test("C52 嵌入的群聊页把回复方式告诉工作台：打开时和切换时都发，独立打开和项目群不发", () => {
  const fn = (name) => chat.match(new RegExp(`function ${name}\\([\\s\\S]*?\\n}`))[0];
  for (const [embedded, kind, expected] of [[true, "general", ["parallel", "relay"]], [false, "general", []], [true, "project", []]]) {
    const messages = [];
    const context = vm.createContext({ messages, embedded, S: { group: "g-1", kind, groups: [G1], max: 3 }, location: { origin: "o" },
      window: { parent: { postMessage: (data, origin) => messages.push([data.type, data.group, data.mode, origin]) } },
      localStorage: { setItem() {} }, document: { querySelectorAll: () => [] }, $: () => ({ replaceChildren() {} }), el: () => ({}) });
    vm.runInContext(`${chatTr} let mode = "parallel"; ${fn("setMode")} ${fn("renderInfo")} renderInfo(); setMode("relay");`, context);
    assert.deepEqual(messages, expected.map((mode) => ["nexus-mode", "g-1", mode, "o"]));
  }
});

test("C51 通用群右栏的用量说明写在「本群信息」下方，次数按成员数", async () => {
  const ui = await open("g-1"), sections = Array.from(ui.b["group-info"].children);
  assert.deepEqual(sections.map((s) => ui.text(s.children[0])), ["群成员 · 本群今日用量", "本群信息"]);
  assert.equal(ui.text(sections[1].children.at(-1)), "一次 @所有人 = 3 次完整 CLI 调用；没有用量数据的回复不计入。");
  ui.reply(chatState("g-1", undefined, { members: members.slice(0, 2) }));
  await ui.loadChat("g-1");
  assert.match(ui.info(), /一次 @所有人 = 2 次完整 CLI 调用/);
});

// ---------- 项目群右栏 ----------

test("Q16 右栏成员行右侧显示最后活动时间，悬停看完整时间；没有活动记录时不写", () => {
  const ui = page(), ago = (min) => new Date(Date.now() - min * 60000).toISOString(), seenAt = ago(8);
  ui.renderState({ project_name: "cgm", tasks: [], in_flight: null, stale_min: 45,
    agents: [{ name: "claude", last_seen_at: seenAt }, { name: "codex", last_seen_at: ago(125) }, { name: "agy", last_seen_at: null }] });
  const rows = Array.from(ui.boxes.agents.children), seen = rows.map((r) => byClass(r, "seen")[0]);
  assert.deepEqual(seen.map((n) => n && ui.text(n)), ["8 分钟前", "2 小时前", undefined]);
  assert.equal(seen[0].title, `最后活动 ${new Date(seenAt).toLocaleString("zh-CN")}`);
  assert.equal(byClass(rows[0], "job-row")[0].children.at(-1), seen[0]);
  assert.doesNotMatch(ui.text(rows[2]), /从未|null|NaN|Invalid/);
});

const lockLines = (ui) => Array.from(ui.boxes["task-lock"].children, ui.text);
function flight(ui, task) {
  const f = { id: 7, key: "T-007", title: "测试", ...task };
  ui.renderState({ project_name: "cgm", tasks: [f], in_flight: f, agents: [] });
}

test("Q18 写入锁一行：谁持有、评审中谁都不能改、其余锁定中；没有在途任务时写空闲", () => {
  const ui = page();
  for (const [task, text] of [[{ status: "doing", owner: "claude" }, "写入锁：Claude 持有"], [{ status: "doing", owner: null }, "写入锁：T-007 锁定中"],
    [{ status: "review", owner: null }, "写入锁：T-007 锁定中"], [{ status: "reviewing", owner: "codex" }, "写入锁：评审中，谁都不能改文件"],
    [{ status: "approve", owner: null }, "写入锁：T-007 锁定中"]]) {
    flight(ui, task);
    assert.equal(lockLines(ui)[1], text);
  }
  ui.show(null);
  assert.deepEqual(lockLines(ui), []);
  assert.match(ui.text(ui.boxes.task), /当前没有在途任务，写入锁空闲/);
  ui.run('S = null; ERR.state = "后台停了"; render()');  // 读不到任务：不写锁的状态
  assert.deepEqual(lockLines(ui), []);
  assert.doesNotMatch(ui.text(ui.boxes.task), /写入锁/);
  assert.match(html, /<div id="task"><\/div>\s*<div id="task-lock"><\/div>\s*<div id="task-actions">/);  // 在测试结果下方、按钮上方
});

test("Q19 G30 独立评审一行：平时写已启用，评审中写明指纹记录时间，发现篡改时变红", () => {
  const ui = page(), claimed_at = new Date(Date.now() - 60000).toISOString(), at = ui.run(`fmtShortTime(${JSON.stringify(claimed_at)})`);
  for (const status of ["doing", "review", "approve"]) {
    flight(ui, { status, owner: null, claimed_at });
    assert.equal(lockLines(ui)[0], "独立评审已启用", status);
  }
  flight(ui, { status: "reviewing", owner: "codex", claimed_at });
  assert.equal(lockLines(ui)[0], `独立评审已启用 · 指纹 ${at} 已记录`);
  assert.equal(ui.boxes["task-lock"].children[0].className, "");
  flight(ui, { status: "reviewing", owner: "codex", claimed_at: null });  // 接口没给时间：不写
  assert.equal(lockLines(ui)[0], "独立评审已启用");
  flight(ui, { status: "reviewing", owner: "codex", claimed_at, tamper: true, tamper_recovered: false });
  assert.equal(lockLines(ui)[0], `独立评审检测到篡改：评审期间工作区有变化 · 指纹 ${at} 已记录`);
  assert.equal(ui.boxes["task-lock"].children[0].className, "err");
  flight(ui, { status: "approve", owner: null, tamper: true, tamper_recovered: true });
  assert.equal(lockLines(ui)[0], "独立评审已启用");
});

test("右栏 340px 宽时新增的文字不溢出：长路径和长句能在任意处换行，成员行的任务标题让位给最后活动时间", () => {
  const css = styles(html), rule = (selector) => { const at = css.indexOf(`\n  ${selector} {`); assert.ok(at >= 0, selector); return css.slice(at, css.indexOf("}", at)); };
  assert.match(css, /--rw: 340px/);
  for (const selector of ["#task-lock", "#group-info", "dl.ginfo dd"]) assert.match(rule(selector), /overflow-wrap: anywhere/, selector);
  assert.match(rule("dl.ginfo"), /grid-template-columns: auto minmax\(0, 1fr\)/);
  assert.match(rule(".job-row .job"), /flex: 1; min-width: 0/);
  assert.match(rule(".agent .job"), /overflow: hidden; text-overflow: ellipsis/);
  assert.match(rule(".job-row .seen"), /flex: none/);
});
