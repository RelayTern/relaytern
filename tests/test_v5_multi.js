// node --test tests/test_v5_multi.js
// H2 多项目切换：子项目页面在 /p/<名称>/ 下打开，本项目的请求和链接都加上项目前缀；总入口的 /api/hub/… 始终用根路径。
"use strict";
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { test } = require("node:test");
const { html, page, chat, chatTr, storage } = require("./v5_dom");

const tick = () => new Promise((resolve) => setImmediate(resolve));
const hub = {
  hub: { name: "cgm", path: "F:\\CGM" },
  error: "",
  projects: [
    { name: "demo-a", path: "F:\\Projects\\demo-a", status: "running", label: "运行中", reason: "" },
    { name: "demo-b", path: "F:\\demo-b-app", status: "running", label: "运行中", reason: "" },
    { name: "broken", path: "F:\\broken", status: "stopped", label: "已停止", reason: "看板子进程已退出（退出码 1）", log: [] },
    { name: "fresh", path: "F:\\fresh", status: "starting", label: "启动中", reason: "" },
  ],
};
function find(node, test) {
  if (typeof node === "string") return [];
  return (test(node) ? [node] : []).concat(Array.from(node.children).flatMap((n) => find(n, test)));
}
const links = (box) => Array.from(box.children);
const SUB = "/p/demo-a/";

async function withHub(ui) {  // 读一次项目列表（左栏、下拉菜单都用它）
  ui.reply(hub);
  await ui.run("loadHub()");
  await tick();
}

// ---------- 项目前缀的计算 ----------

function chatFunction(name) {  // 从 chat.html 的脚本里取出一个顶层函数（按花括号配对）
  const start = chat.indexOf(`function ${name}(`);
  assert.ok(start >= 0, name);
  let depth = 0, i = chat.indexOf("{", chat.indexOf(")", start));
  for (;; i++) {
    depth += { "{": 1, "}": -1 }[chat[i]] || 0;
    if (depth === 0) return (chat.slice(start - 6, start) === "async " ? "async " : "") + chat.slice(start, i + 1);
  }
}

function chatPageAt(pathname) {  // chat.html 里拼地址的函数，在给定路径下运行；fetch 只记下地址
  const calls = [], context = vm.createContext({ location: { pathname, port: "8765" }, calls, AbortSignal });
  vm.runInContext(`
    const GROUP = "g 1";
    let S = { group: "g 1", project: "demo-a", groups: [] };
    const el = (tag, props, ...kids) => ({ tag, ...props, kids });
    const fetch = async (url, opts) => { calls.push([opts.method || "GET", url]); return { ok: true, status: 200, json: async () => ({}) }; };
  ` + chatTr + ["baseOf", "local", "q", "writeLimit", "api", "picture", "isSession", "denied", "requestSay", "groupItem", "afterDelete"].map(chatFunction).join("\n"), context);
  return { calls, run: (code) => vm.runInContext(code, context) };
}

test("项目前缀：只认 /p/<小写字母、数字和 -> /，其他情况都是空串；两个页面规则相同", () => {
  const cases = [["/", ""], ["/v5", ""], ["/p/demo-a/", "/p/demo-a"], ["/p/demo-a/#tasks", "/p/demo-a"], ["/p/demo-a/v5", "/p/demo-a"],
    ["/p/a-1/chat", "/p/a-1"], ["/p/demo-a", ""], ["/p/Demo-a/", ""], ["/p/demo_a/", ""], ["/p/demo.a/", ""], ["/p//", ""],
    ["/p/../", ""], ["/p/%2e%2e/", ""], ["/p/demo%2Fa/", ""], ["/x/p/demo-a/", ""], ["//p/demo-a/", ""], ["", ""], [undefined, ""]];
  const v5 = page(), standalone = chatPageAt("/");
  for (const [path, want] of cases) {
    assert.equal(v5.run(`baseOf(${JSON.stringify(path)})`), want, `v5 ${path}`);
    assert.equal(standalone.run(`baseOf(${JSON.stringify(path)})`), want, `chat ${path}`);
  }
  for (const [pathname, base] of [["/", ""], ["/v5", ""], [SUB, "/p/demo-a"], ["/p/Bad/", ""]]) {
    assert.equal(page("", undefined, true, undefined, pathname).run('local("/api/state")'), base + "/api/state", pathname);
    assert.equal(chatPageAt(pathname).run('local("/chat")'), base + "/chat", pathname);
  }
});

// ---------- 所有本项目地址都经过前缀 ----------

const REQUEST = /(["'`])(\/(?:api|chat)\b[^"'`]*)/g;
function literals(source) {  // 页面里所有以 /api、/chat 开头的字符串字面量，和它前面紧挨着的调用
  return Array.from(source.matchAll(REQUEST), (m) => ({ text: m[2], before: source.slice(Math.max(0, m.index - 40), m.index) }));
}
const caller = (before) => before.match(/\b(\w+)\(\s*$/)?.[1];

test("v5.html：所有 /api、/chat 字面量都经过 local() 或 api()，只有 /api/hub/ 留在根路径", () => {
  const found = literals(html);
  assert.ok(found.length >= 30, `只找到 ${found.length} 个`);
  const PREFIXED = ["api", "local", "postAction", "preview", "autoAct", "checkAct", "keyAct"];  // 后五个都经过 api()，下面的测试、test_v5_health.js 和 test_v5_keys.js 实际调用验证
  for (const { text, before } of found) {
    if (caller(before) === "startsWith") { assert.equal(text, "/api/hub/"); continue; }  // api() 里判断总入口接口，不是请求
    assert.ok(PREFIXED.includes(caller(before)), `${text} 前面是 ${JSON.stringify(before)}`);
    if (text.startsWith("/api/hub/")) assert.equal(caller(before), "api", text);
  }
  const texts = found.map((f) => f.text);
  for (const must of ["/api/stream", "/api/state", "/api/hub/projects"]) assert.ok(texts.includes(must), must);
  assert.ok(texts.some((t) => t.startsWith("/chat?embed=1&group=")) && texts.some((t) => t.startsWith("/api/auto/logs/")));
  assert.match(html, /new EventSource\(local\("\/api\/stream"\)\)/);
  assert.equal(html.match(/\bfetch\(/g).length, 1);  // 只有 api() 里一处 fetch
  assert.match(html, /fetch\(project != null .*path\.startsWith\("\/api\/hub\/"\) \? path : local\(path\),/);
});

test("chat.html：所有 /api、/chat 字面量都经过 q()、local() 或 api()", () => {
  const found = literals(chat);
  assert.ok(found.length >= 15, `只找到 ${found.length} 个`);
  for (const { text, before } of found) {
    if (caller(before) === "startsWith") { assert.equal(text, "/api/chat/"); continue; }  // api() 里判断要不要带 ?group=
    assert.ok(["api", "q", "local"].includes(caller(before)), `${text} 前面是 ${JSON.stringify(before)}`);
  }
  const texts = found.map((f) => f.text);
  for (const must of ["/api/chat/stream", "/api/auto/tasks", "/chat"]) assert.ok(texts.includes(must), must);
  assert.ok(texts.some((t) => t.startsWith("/api/chat/avatars/")) && texts.some((t) => t.startsWith("/api/chat/files/")));
  assert.match(chat, /new EventSource\(q\("\/api\/chat\/stream"\)\)/);
  assert.match(chat, /location\.href = local\(`\/chat\?group=/);  // 新建群后跳转
  assert.match(chat, /location\.href = afterDelete\(/);  // 删除当前群后跳转
  assert.match(chat, /\$\("console-link"\)\.href = local\("\/"\)/);
  assert.equal(chat.match(/\bfetch\(/g).length, 1);
});

test("v5.html 在 /p/demo-a/ 下：接口、EventSource、群聊 iframe、日志链接都带前缀，/api/hub 不带", async () => {
  const ui = page("#settings", undefined, true, undefined, SUB), b = ui.boxes;
  ui.reply({ project: "demo-a", group: "demo-a", groups: [{ id: "demo-a", kind: "project" }], members: [] });
  await ui.loadChat("");
  assert.deepEqual(ui.calls.at(-1), ["GET", "/p/demo-a/api/chat/state?after=9007199254740991", undefined]);
  assert.equal(b.chat.src, "/p/demo-a/chat?embed=1&group=demo-a&theme=dark");
  ui.run("connect()");
  assert.deepEqual(ui.sources, ["/p/demo-a/api/stream"]);
  for (let i = 0; i < 6; i++) ui.reply({});
  await ui.refreshPage();
  assert.deepEqual(ui.calls.slice(-7).map((c) => c[1]), ["/p/demo-a/api/state", "/p/demo-a/api/auto/state", "/p/demo-a/api/push/status",
    "/p/demo-a/api/auto/notify", "/p/demo-a/api/auth/keys", "/p/demo-a/api/connections", "/api/hub/doctor"]);
  ui.renderState({ project_name: "demo-a", tasks: [] }, { owner: true, max_rounds: 3, tasks: { "T-001": { rounds: 1, logs: ["1-claude.log"] } } });
  const log = ui.run(`autoTaskItem({ id: 1, key: "T-001", status: "done", title: "x" })`);
  assert.deepEqual(find(log, (n) => n.tagName === "A").map((a) => a.href), ["/p/demo-a/api/auto/logs/T-001/1-claude.log"]);
  ui.calls.length = 0;
  for (const code of ['autoAct("/api/auto/on", "ok")', 'preview("/api/push/preview", "task-error", "x")',
                      'postAction("/api/auto/clean", { tasks: [] }, () => "ok", "x")', 'api("/api/tasks/7")',
                      'keyAct("/api/auth/keys/1/grant", { grant: "push", on: true }, () => {})']) {
    ui.reply({});
    await ui.run(code);
  }
  assert.deepEqual(ui.calls.map((c) => c[1]), ["/p/demo-a/api/auto/on", "/p/demo-a/api/push/preview", "/p/demo-a/api/auto/clean",
    "/p/demo-a/api/tasks/7", "/p/demo-a/api/auth/keys/1/grant"]);
  ui.calls.length = 0;
  await withHub(ui);
  ui.reply({});
  ui.reply(hub);
  await ui.run('startProject("broken")');
  assert.deepEqual(ui.calls.map((c) => c[1]), ["/api/hub/projects", "/api/hub/projects/broken/start", "/api/hub/projects"]);
});

test("在 / 下和原来完全一样：地址都不带前缀", async () => {
  const ui = page("#settings", undefined, true, undefined, "/"), b = ui.boxes;  // 显式在根路径 / 下打开
  ui.reply({ project: "cgm", group: "cgm", groups: [], members: [] });
  await ui.loadChat("");
  assert.equal(b.chat.src, "/chat?embed=1&group=cgm&theme=dark");
  ui.run("connect()");
  assert.deepEqual(ui.sources, ["/api/stream"]);
  for (let i = 0; i < 6; i++) ui.reply({});
  await ui.refreshPage();
  assert.deepEqual(ui.calls.map((c) => c[1]), ["/api/chat/state?after=9007199254740991", "/api/state", "/api/auto/state",
    "/api/push/status", "/api/auto/notify", "/api/auth/keys", "/api/connections", "/api/hub/doctor"]);
  const standalone = chatPageAt("/chat");
  assert.equal(standalone.run('q("/api/chat/state?after=1")'), "/api/chat/state?after=1&group=g%201");
  assert.equal(standalone.run('afterDelete([{ id: "x", kind: "general" }], "x")'), "/chat");
});

test("chat.html 在 /p/demo-a/ 下：接口、头像和图片、群链接、跳转都带前缀", async () => {
  const c = chatPageAt("/p/demo-a/chat");
  assert.equal(c.run('q("/api/chat/state?after=1")'), "/p/demo-a/api/chat/state?after=1&group=g%201");
  assert.equal(c.run('q("/api/chat/stream")'), "/p/demo-a/api/chat/stream?group=g%201");
  assert.equal(c.run('q(`/api/chat/avatars/${encodeURIComponent("cl/a")}`)'), "/p/demo-a/api/chat/avatars/cl%2Fa?group=g%201");
  assert.equal(c.run('picture({ id: 5 }, "a b.png").src'), "/p/demo-a/api/chat/files/5/a%20b.png?group=g%201");
  await c.run('api("/api/tasks", { title: "t" })');
  await c.run('api("/api/chat/stop", {})');
  await c.run('api("/api/chat/groups", undefined, "DELETE", "x")');
  assert.deepEqual(c.calls.map((call) => [...call]), [["POST", "/p/demo-a/api/tasks"], ["POST", "/p/demo-a/api/chat/stop?group=g%201"],
    ["DELETE", "/p/demo-a/api/chat/groups?group=x"]]);
  assert.equal(c.run('groupItem({ id: "g 2", kind: "project" }, "").kids[0].href'), "/p/demo-a/chat?group=g%202");
  const three = '[{ id: "x", kind: "general" }, { id: "y", kind: "general" }]';
  assert.equal(c.run(`afterDelete(${three}, "x")`), "/p/demo-a/chat?group=y");
  assert.equal(c.run(`afterDelete([{ id: "x", kind: "general" }], "x")`), "/p/demo-a/chat");
});

// ---------- 切换项目 ----------

test("左栏「项目」：总入口跳到 /，其他项目跳到 /p/<名称>/，都保留 hash；当前项目高亮，没在运行的不能点", async () => {
  const ui = page("#tasks", undefined, true, undefined, SUB), b = ui.boxes;
  ui.show("approve", null, ui.push, "demo-a");
  await withHub(ui);
  const items = links(b["hub-list"]);
  assert.deepEqual(items.map(ui.text), ["cgm（总入口）", "demo-a", "demo-b", "broken", "fresh"]);
  assert.deepEqual(items.map((a) => a["aria-current"]), [undefined, "page", undefined, undefined, undefined]);
  assert.deepEqual(items.map((a) => a.href), ["/", "/p/demo-a/", "/p/demo-b/", undefined, undefined]);
  for (const [i, why] of [[3, "已停止：看板子进程已退出（退出码 1）"], [4, "启动中"]]) {
    assert.equal(items[i]["aria-disabled"], "true");
    assert.equal(items[i].onclick, undefined);
    assert.equal(items[i].title, why);  // 悬停显示原因
  }
  items[0].click();
  assert.equal(ui.location.href, "/#tasks");
  items[2].click();
  assert.equal(ui.location.href, "/p/demo-b/#tasks");
  ui.navigate("#settings");
  links(b["hub-list"])[2].click();
  assert.equal(ui.location.href, "/p/demo-b/#settings");
  ui.location.hash = "#git/history";
  links(b["hub-list"])[0].click();
  assert.equal(ui.location.href, "/#git/history");

  const root = page("#tasks");  // 在总入口：总入口那一行高亮
  await withHub(root);
  const rootItems = links(root.boxes["hub-list"]);
  assert.deepEqual(rootItems.map((a) => a["aria-current"]), ["page", undefined, undefined, undefined, undefined]);
  rootItems[1].click();
  assert.equal(root.location.href, "/p/demo-a/#tasks");
});

test("顶部品牌区旁边显示当前项目名，下拉菜单和左栏一致", async () => {
  const ui = page("", undefined, true, undefined, SUB), b = ui.boxes;
  assert.match(html, /<div class="brand">[\s\S]*?<details class="proj-switch" id="proj-switch" hidden>\s*<summary id="proj-current"[^>]*><\/summary>\s*<div class="menu list" id="proj-menu"[^>]*><\/div>\s*<\/details>\s*<\/div>/);
  ui.show("approve", null, ui.push, "demo-a-board");  // 子项目页面以地址里的名称为准
  assert.equal(b["proj-switch"].hidden, false);
  assert.equal(ui.text(b["proj-current"]), "demo-a");
  await withHub(ui);
  const menu = links(b["proj-menu"]), left = links(b["hub-list"]);
  assert.notEqual(menu[0], left[0]);
  const view = (a) => [ui.text(a), a.href, a["aria-current"], a["aria-disabled"], a.title];
  assert.deepEqual(menu.map(view), left.map(view));
  ui.location.hash = "#security";
  menu[2].click();
  assert.equal(ui.location.href, "/p/demo-b/#security");
  const root = page();
  assert.equal(root.text(root.boxes["proj-current"]), "cgm");
});

test("项目页：运行中的项目（包括总入口）每行一个「打开」按钮，保留 hash", async () => {
  const ui = page("", undefined, true, undefined, SUB), b = ui.boxes;
  ui.reply(hub);
  ui.navigate("#projects");
  await tick();
  const rows = find(b["projects-panel"], (n) => n.className === "hub-row");
  const opens = rows.map((r) => ui.buttons(r).find((btn) => ui.text(btn) === "打开"));
  assert.deepEqual(rows.map((r) => ui.text(r.children[0])), ["cgm（总入口）", "demo-a", "demo-b", "broken", "fresh"]);
  assert.deepEqual(opens.map(Boolean), [true, true, true, false, false]);
  opens[2].click();
  assert.equal(ui.location.href, "/p/demo-b/#projects");
  opens[0].click();
  assert.equal(ui.location.href, "/#projects");
  assert.ok(ui.buttons(rows[3]).some((btn) => ui.text(btn) === "启动"));  // 已停止的仍然是「启动」
});

test("子项目页面没有通用群：工作台左栏显示「通用群在总入口」，链接到 /；总入口照常", async () => {
  const ui = page("", undefined, true, undefined, SUB), b = ui.boxes;
  ui.reply({ project: "demo-a", group: "demo-a", groups: [{ id: "demo-a", kind: "project" }], members: [] });
  await ui.loadChat("");
  const hint = links(b["general-groups"]);
  assert.deepEqual(hint.map((a) => [a.tagName, a.href, ui.text(a)]), [["A", "/", "通用群在总入口"]]);
  const header = ui.buttons(b["workspace-groups"]).find((btn) => btn["aria-controls"] === "general-groups");
  assert.equal(ui.text(header).trim(), "通用群");  // 子项目页面不显示通用群个数
  const root = page();
  root.reply({ project: "cgm", group: "cgm", groups: [{ id: "cgm", kind: "project" }, { id: "g1", kind: "general", name: "闲聊" }], members: [] });
  await root.loadChat("");
  assert.deepEqual(links(root.boxes["general-groups"]).map((n) => [n.tagName, root.text(n)]), [["BUTTON", "闲聊"]]);
});

test("主题等外观设置所有项目共用一份；分组折叠状态按项目记", () => {
  const store = storage("light");
  const sub = page("", store, true, undefined, SUB), root = page("", store);
  for (const ui of [sub, root]) assert.equal(ui.root.dataset.theme, "light");  // 同源，localStorage 同一份
  assert.match(html, /localStorage\.getItem\("nexus:" \+ key\)/);  // 外观键（nexus:theme、nexus:accent、nexus:fontSize）不带项目
  assert.doesNotMatch(html + chat, /nexus:\$\{(?:baseOf|currentProject|local)/);
  sub.show("approve", null, sub.push, "demo-a");
  root.show("approve", null, root.push, "cgm");
  const header = (ui) => ui.buttons(ui.boxes["workspace-groups"]).find((btn) => btn["aria-controls"] === "project");
  header(sub).click();
  assert.equal(store.getItem("nexus:v5:demo-a:project"), "true");
  assert.equal(store.getItem("nexus:v5:cgm:project"), null);
  assert.equal(header(root)["aria-expanded"], "false");
});
