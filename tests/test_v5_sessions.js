// node --test tests/test_v5_sessions.js
// H5 项目内多会话：左栏「会话」列出项目群和本项目的会话，可以新建、删除、切换，按项目记住上次所在的会话。
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const vm = require("node:vm");
const { html, page, chat, chatTr } = require("./v5_dom");

const tick = () => new Promise((resolve) => setImmediate(resolve));
const EVIL ='<img src=x onerror="alert(1)">话题';
const MAIN = { id: "main", name: "main", kind: "project" };
const S1 = { id: "s1", name: "接口设计", kind: "project", created_at: "2026-12-17T00:00:00+00:00" };
const S2 = { id: "g-abc123", name: EVIL, kind: "project", created_at: "2026-12-17T00:00:00+00:00" };
const GENERAL = { id: "g1", name: "闲聊", kind: "general" };

function storage(initial = {}) {
  const data = new Map(Object.entries(initial));
  return { data, getItem: (key) => data.get(key) ?? null, setItem: (key, value) => data.set(key, String(value)) };
}

function chatState(group, groups = [MAIN, S1, S2, GENERAL], project = "cgm") {
  return { project, group, main: "main", kind: groups.find((g) => g.id === group)?.kind || "project", groups, members: [] };
}

function open(pathname = "/v5", store = storage()) {
  const ui = page("", store, true, undefined, pathname);
  const rows = () => Array.from(ui.boxes.sessions.children);
  const button = (row) => row.tagName === "BUTTON" ? row : row.children[0];
  const del = (row) => row.tagName === "BUTTON" ? null : row.children[1];
  return { ...ui, store, rows, button, del };
}

async function loaded(ui, group = "main", groups) {
  ui.reply(chatState(group, groups));
  await ui.loadChat(group === "main" ? "" : group);
}

test("左栏「会话」列出项目群和本项目的所有会话，当前会话高亮，点击切换 iframe", async () => {
  const ui = open();
  await loaded(ui);
  const rows = ui.rows();
  assert.deepEqual(rows.map((r) => ui.text(ui.button(r))), ["项目群（main）", "接口设计", EVIL]);
  assert.deepEqual(rows.map((r) => ui.button(r)["aria-pressed"]), ["true", "false", "false"]);
  assert.deepEqual(Array.from(ui.boxes["general-groups"].children).map(ui.text), ["闲聊"]);  // 通用群单独一组
  const header = ui.buttons(ui.boxes["workspace-groups"]).find((b) => b["aria-controls"] === "sessions");
  assert.equal(ui.text(header).replace(/\s+/g, ""), "会话3");
  assert.equal(ui.boxes["new-session"].disabled, false);

  ui.reply(chatState("s1"));
  ui.button(rows[1]).click();
  await tick();
  assert.deepEqual(ui.calls.at(-1), ["GET", "/api/chat/state?after=9007199254740991&group=s1", undefined]);
  assert.equal(ui.boxes.chat.src, "/chat?embed=1&group=s1&theme=dark");
  assert.deepEqual(ui.rows().map((r) => ui.button(r)["aria-pressed"]), ["false", "true", "false"]);
  assert.equal(ui.text(ui.boxes.gname), "接口设计");
});

test("项目群 main 没有删除入口，会话右侧有；对 main 调用删除也不会打开确认框", async () => {
  const ui = open();
  await loaded(ui);
  const rows = ui.rows();
  assert.equal(rows[0].tagName, "BUTTON");  // main 只有一个切换按钮
  assert.equal(ui.del(rows[0]), null);
  for (const row of rows.slice(1)) {
    assert.equal(row.className, "sess-row");
    assert.equal(ui.del(row).className, "sess-del");
    assert.match(ui.del(row)["aria-label"], /^删除会话「/);
  }
  ui.run('askDeleteSession({ id: "main", name: "main", kind: "project" })');
  ui.run('askDeleteSession({ id: "g1", name: "闲聊", kind: "general" })');  // 接口没有说这是总入口（general）：通用群也不能删
  assert.equal(ui.boxes["sessdel-dialog"].open, undefined);
});

test("新建会话：弹出名称输入框，名称为空时不能创建，创建 kind=project 的会话后自动切过去", async () => {
  const ui = open();
  await loaded(ui, "main", [MAIN]);
  ui.boxes["new-session"].click();
  const dialog = ui.boxes["session-dialog"], name = ui.boxes["session-name"], ok = ui.boxes["session-ok"];
  assert.equal(dialog.open, true);
  assert.equal(name.value, "");
  assert.equal(ok.disabled, true);  // 名称为空
  name.value = "   ";
  name.oninput();
  assert.equal(ok.disabled, true);
  name.value = "接口设计";
  name.oninput();
  assert.equal(ok.disabled, false);

  ui.reply({ error: "已有同名的群或会话「接口设计」（id=s1），请换个名字。" }, 400);  // 失败：确认框不关，写明原因
  const before = ui.calls.length;
  await ok.click();
  assert.deepEqual(ui.calls.at(-1), ["POST", "/api/chat/groups", { name: "接口设计", kind: "project" }]);
  assert.equal(dialog.open, true);
  assert.match(ui.text(ui.boxes["session-error"]), /新建会话失败：已有同名/);
  assert.equal(ui.calls.length, before + 1);

  ui.reply(S1);
  ui.reply(chatState("s1", [MAIN, S1]));
  await ok.click();
  assert.equal(dialog.open, false);
  assert.deepEqual(ui.calls.slice(-2).map((c) => [c[0], c[1]]), [["POST", "/api/chat/groups"],
    ["GET", "/api/chat/state?after=9007199254740991&group=s1"]]);
  assert.equal(ui.boxes.chat.src, "/chat?embed=1&group=s1&theme=dark");
  assert.deepEqual(ui.rows().map((r) => ui.button(r)["aria-pressed"]), ["false", "true"]);
  assert.equal(ui.store.getItem("nexus:v5:session:"), "s1");
  assert.match(ui.text(ui.boxes.toast), /已新建会话「接口设计」/);
});

test("删除会话：先弹页面内确认框（写明聊天记录和附件会一起删除），取消不发请求；确认后删除，删的是当前会话就回到 main", async () => {
  const ui = open();
  await loaded(ui, "s1");
  const dialog = ui.boxes["sessdel-dialog"], before = ui.calls.length;
  const desc = html.slice(html.indexOf('<dialog id="sessdel-dialog"'), html.indexOf("</dialog>", html.indexOf('<dialog id="sessdel-dialog"')));
  assert.match(desc, /聊天记录和附件会一起删除/);
  assert.match(desc, /<b id="sessdel-name"><\/b>/);

  ui.del(ui.rows()[1]).click();
  assert.equal(dialog.open, true);
  assert.equal(ui.text(ui.boxes["sessdel-name"]), "接口设计");
  ui.boxes["sessdel-cancel"].click();
  assert.equal(dialog.open, false);
  assert.equal(ui.calls.length, before);  // 取消：什么请求都不发

  ui.del(ui.rows()[1]).click();
  ui.reply({ error: "删除群的文件失败（模拟），群仍然保留，请稍后重试。" }, 400);
  await ui.boxes["sessdel-ok"].click();
  assert.deepEqual(ui.calls.at(-1), ["DELETE", "/api/chat/groups?group=s1", undefined]);
  assert.equal(dialog.open, true);  // 失败：确认框不关，可以重试
  assert.match(ui.text(ui.boxes["sessdel-error"]), /删除会话失败：删除群的文件失败/);
  assert.equal(ui.boxes["sessdel-ok"].disabled, false);

  ui.reply({ ok: true });
  ui.reply(chatState("main", [MAIN, S2, GENERAL]));
  await ui.boxes["sessdel-ok"].click();
  assert.equal(dialog.open, false);
  assert.deepEqual(ui.calls.slice(-2).map((c) => [c[0], c[1]]), [["DELETE", "/api/chat/groups?group=s1"],
    ["GET", "/api/chat/state?after=9007199254740991"]]);
  assert.equal(ui.boxes.chat.src, "/chat?embed=1&group=main&theme=dark");
  assert.deepEqual(ui.rows().map((r) => ui.text(ui.button(r))), ["项目群（main）", EVIL]);

  ui.del(ui.rows()[1]).click();  // 删别的会话：停在当前会话
  ui.reply({ ok: true });
  ui.reply(chatState("main", [MAIN]));
  await ui.boxes["sessdel-ok"].click();
  assert.deepEqual(ui.calls.slice(-2).map((c) => [c[0], c[1]]), [["DELETE", "/api/chat/groups?group=g-abc123"],
    ["GET", "/api/chat/state?after=9007199254740991&group=main"]]);
});

test("记住上次所在的会话：按项目分别记，刷新后停在那里；记的会话已不存在时回到 main", async () => {
  const store = storage({ "nexus:v5:session:": "s1", "nexus:v5:session:demo-a": "gone" });
  const root = open("/v5", store);
  root.reply(chatState("s1"));
  await root.run("startChat()");
  assert.deepEqual(root.calls.at(-1), ["GET", "/api/chat/state?after=9007199254740991&group=s1", undefined]);
  assert.equal(root.boxes.chat.src, "/chat?embed=1&group=s1&theme=dark");

  const sub = open("/p/demo-a/", store);  // 子项目记的会话已被删除：接口 400，回到项目群并改记 main
  sub.reply({ error: "群 'gone' 不存在。" }, 400);
  sub.reply(chatState("main", [MAIN], "demo-a"));
  await sub.run("startChat()");
  assert.deepEqual(sub.calls.slice(-2).map((c) => c[1]), ["/p/demo-a/api/chat/state?after=9007199254740991&group=gone",
    "/p/demo-a/api/chat/state?after=9007199254740991"]);
  assert.equal(sub.boxes.chat.src, "/p/demo-a/chat?embed=1&group=main&theme=dark");
  assert.equal(store.getItem("nexus:v5:session:demo-a"), "main");
  assert.equal(store.getItem("nexus:v5:session:"), "s1");  // 别的项目不受影响

  const empty = open("/v5", storage());  // 没记过：打开项目群
  empty.reply(chatState("main"));
  await empty.run("startChat()");
  assert.deepEqual(empty.calls.at(-1)[1], "/api/chat/state?after=9007199254740991");

  const broken = { getItem() { throw Error("禁止访问"); }, setItem() { throw Error("禁止访问"); } };
  const locked = open("/v5", broken);  // 浏览器禁止 localStorage：照常打开项目群
  locked.reply(chatState("main"));
  await locked.run("startChat()");
  assert.equal(locked.boxes.chat.src, "/chat?embed=1&group=main&theme=dark");
});

test("子项目页面（/p/<名称>/）下新建、删除、切换会话的请求都带项目前缀", async () => {
  const ui = open("/p/demo-a/");
  ui.reply(chatState("main", [MAIN, S1], "demo-a"));
  await ui.loadChat("");
  ui.boxes["new-session"].click();
  ui.boxes["session-name"].value = "新话题";
  ui.boxes["session-name"].oninput();
  ui.reply({ id: "new", name: "新话题", kind: "project" });
  ui.reply(chatState("new", [MAIN, S1, { id: "new", name: "新话题", kind: "project" }], "demo-a"));
  await ui.boxes["session-ok"].click();
  ui.del(ui.rows()[1]).click();
  ui.reply({ ok: true });
  ui.reply(chatState("new", [MAIN, { id: "new", name: "新话题", kind: "project" }], "demo-a"));
  await ui.boxes["sessdel-ok"].click();
  assert.deepEqual(ui.calls.slice(1).map((c) => [c[0], c[1]]), [
    ["POST", "/p/demo-a/api/chat/groups"], ["GET", "/p/demo-a/api/chat/state?after=9007199254740991&group=new"],
    ["DELETE", "/p/demo-a/api/chat/groups?group=s1"], ["GET", "/p/demo-a/api/chat/state?after=9007199254740991&group=new"]]);
  assert.equal(ui.boxes.chat.src, "/p/demo-a/chat?embed=1&group=new&theme=dark");
});

test("会话名称一律按纯文本渲染：左栏、中栏标题、删除确认框", async () => {
  const ui = open();
  await loaded(ui, S2.id);
  const row = ui.rows()[2], label = ui.button(row);
  assert.deepEqual(Array.from(label.children), [EVIL]);  // 文本节点，不是解析出来的元素
  assert.equal(ui.del(row).title, `删除会话「${EVIL}」`);  // 属性值，不是标记
  assert.equal(ui.text(ui.boxes.gname), EVIL);
  ui.del(row).click();
  assert.deepEqual(Array.from(ui.boxes["sessdel-name"].children), [EVIL]);
  const section = html.slice(html.indexOf("// ---------- 项目会话（H5）"), html.indexOf("// ---------- 设置视图"));
  assert.ok(section.includes("function askDeleteSession("));
  assert.doesNotMatch(section, /innerHTML|insertAdjacentHTML|outerHTML/);
});

function chatFunction(name) {  // 从 chat.html 的脚本里取出一个顶层函数（按花括号配对）
  const start = chat.indexOf(`function ${name}(`);
  assert.ok(start >= 0, name);
  let depth = 0, i = chat.indexOf("{", chat.indexOf(")", start));
  for (;; i++) {
    depth += { "{": 1, "}": -1 }[chat[i]] || 0;
    if (depth === 0) return chat.slice(start, i + 1);
  }
}

test("独立群聊页（chat.html）删除会话的确认框写明聊天记录和附件会一起删除；通用群保留原提示；项目群 main 不打开", () => {
  const start = chat.indexOf('<dialog id="del-dialog"'), dialog = chat.slice(start, chat.indexOf("</dialog>", start));
  assert.match(dialog, /<p class="warn" id="del-warn">/);
  const context = vm.createContext({});
  vm.runInContext(`
    const ids = {};
    const $ = (id) => ids[id] || (ids[id] = { id, textContent: "", open: false, showModal() { this.open = true; }, close() { this.open = false; }, focus() {} });
    let S = { group: "main", main: "main", groups: [] }, deleting = null, busy = false;
    function showDelError() {}
  ` + chatTr + ["isSession", "askDelete", "sayDelete"].map(chatFunction).join("\n"), context);
  const shown = (g) => JSON.parse(vm.runInContext(`$("del-dialog").close(); askDelete(${JSON.stringify(g)});
    JSON.stringify({ open: $("del-dialog").open, title: $("del-title").textContent, kind: $("del-kind").textContent,
                     warn: $("del-warn").textContent, name: $("del-name").textContent })`, context));  // vm 里的对象原型不同：转成 JSON 再比较
  assert.deepEqual(shown(S1), { open: true, title: "删除会话", kind: "会话", warn: "聊天记录和附件会一起删除，无法恢复。", name: "接口设计" });
  assert.deepEqual(shown(GENERAL), { open: true, title: "删除通用群", kind: "通用群", warn: "聊天记录和图片将被永久删除，无法恢复。", name: "闲聊" });
  assert.equal(shown(MAIN).open, false);  // 项目群 main：不打开确认框
});
