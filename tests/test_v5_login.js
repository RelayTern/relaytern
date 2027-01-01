// node --test tests/test_v5_login.js
// T-134 登录：收到 401 后提示一次、不再请求；设置页「退出所有登录」；登录页用地址里的登录码换登录状态。
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const { test } = require("node:test");
const { page, chat, chatTr } = require("./v5_dom");

const EXPIRED = "登录已过期，请双击 start-nexus.bat 重新打开";
const refused = async () => ({ status: 401, data: { error: EXPIRED } });
const quiet = async (ui) => {  // 过很久、切走再切回来、手动刷新：都不再请求，也不再重连
  const [calls, sources] = [ui.calls.length, ui.sources.length];
  for (let i = 0; i < 5; i++) await ui.elapse(600000);
  await ui.setVisible(false);
  await ui.setVisible(true);
  await ui.elapse(600000);
  await ui.run("refresh()");
  assert.deepEqual([ui.calls.length, ui.sources.length, ui.live()], [calls, sources, 0]);
};

test("打开着的页面登录过期：事件流被拒绝后重新读一次，收到 401 就提示，不反复重试", async () => {
  let expired = false;
  const ui = page("", undefined, false);
  await ui.boot((url) => expired ? refused()
    : url === "/api/state" ? { status: 200, data: { project_name: "cgm", tasks: [], in_flight: null } }
    : url === "/api/hub/projects" ? { status: 404, data: { detail: "没有" } }
    : url.startsWith("/api/chat/state") ? { status: 200, data: { group: "cgm", groups: [], members: [] } } : { status: 200, data: null });
  await ui.message("hello");
  assert.ok(ui.boxes["login-expired"].hidden);
  expired = true;
  await ui.streamError(true);
  assert.equal(ui.text(ui.boxes["login-expired"]), EXPIRED);
  assert.ok(!ui.boxes["login-expired"].hidden);
  assert.match(ui.text(ui.boxes["pill-conn"]), /登录已过期/);
  await quiet(ui);
});

test("写操作和其他项目的请求收到 401 也一样；其他错误不算登录过期", async () => {
  for (const code of ['api("/api/tasks", {})', 'api("/api/state", undefined, undefined, "shop")']) {
    const ui = page();
    ui.reply({ error: "没有权限" }, 403);
    await assert.rejects(ui.run(code), /没有权限/);
    assert.ok(ui.boxes["login-expired"].hidden);
    ui.reply({ error: EXPIRED }, 401);
    await assert.rejects(ui.run(code), (e) => e.message === EXPIRED && e.status === 401);
    assert.ok(!ui.boxes["login-expired"].hidden);
    await assert.rejects(ui.run(code), (e) => e.message === EXPIRED && e.status === 401);
    assert.equal(ui.calls.length, 2);  // 第三次没有发出去
  }
});

test("设置页「退出所有登录」：确认后才发请求，成功后本页也显示登录已过期；失败时写明原因", async () => {
  const ui = page("#settings"), b = ui.boxes;
  const open = () => ui.buttons(b["settings-sections"]).find((x) => ui.text(x) === "退出所有登录").click();
  open();
  assert.equal(ui.topDialog(), "logout-dialog");
  assert.equal(ui.focused().id, "logout-cancel");
  b["logout-cancel"].click();
  assert.deepEqual([ui.calls.length, b["logout-dialog"].open], [0, false]);
  open();
  ui.reply({ error: "读写不了" }, 503);
  await b["logout-ok"].click();
  assert.equal(b["logout-error"].textContent, "退出失败：读写不了");
  assert.ok(b["logout-dialog"].open && b["login-expired"].hidden);
  ui.reply({ ok: true });
  await b["logout-ok"].click();
  assert.deepEqual(ui.calls.at(-1), ["POST", "/api/auth/logout", {}]);
  assert.ok(!b["logout-dialog"].open && !b["login-expired"].hidden);
  await quiet(ui);
});

test("群聊页：收到 401 后关掉事件流，写明原因，不再请求和重连", async () => {
  const cut = (from, to) => { const at = chat.indexOf(from); assert.ok(at >= 0); return chat.slice(at, chat.indexOf(to, at)); };
  const boxes = {}, streams = [], calls = [];
  let timers = [];
  const context = vm.createContext({
    document: { hidden: false, addEventListener(k, fn) { this["on" + k] = fn; } }, location: { port: "1" }, q: (p) => p, local: (p) => p,
    $: (id) => boxes[id] ||= { style: {} },
    setTimeout(fn) { timers.push(fn); return fn; }, clearTimeout(id) { timers = timers.filter((t) => t !== id); },
    fetch: async (url) => { calls.push(url); return { ok: false, status: 401, json: async () => ({ error: EXPIRED }) }; },
    EventSource: class { static CLOSED = 2; readyState = 1; constructor() { streams.push(this); } close() { this.readyState = 2; } },
  });
  vm.runInContext(chatTr + 'let S = null; async function refresh() { try { await api("/api/chat/state"); } catch (e) { showError(e.message); } }\n'
    + cut("function showError(", "function showInfo(") + cut("function writeLimit(", "// ---------- 消息 ----------")
    + cut("// ---------- 事件流 ----------", "\n// 消息区宽度变化"), context);
  streams[0].readyState = 2;
  streams[0].onerror();
  await new Promise(setImmediate);
  assert.deepEqual([calls.length, boxes.error.textContent, boxes.conn.textContent, timers.length], [1, EXPIRED, "登录已过期", 0]);
  context.document.hidden = true;
  context.document.onvisibilitychange();
  context.document.hidden = false;
  context.document.onvisibilitychange();
  timers.forEach((fn) => fn());
  await new Promise(setImmediate);
  assert.deepEqual([calls.length, streams.length], [1, 1]);
});

const source = fs.readFileSync(path.join(__dirname, "../nexus/static/login.html"), "utf8");
async function loginPage(url, answer, key) {  // key：在页面里输入专用密钥再提交
  const { pathname, hash } = new URL(url, "http://127.0.0.1"), calls = [], went = [], history = [], boxes = { how: { textContent: "怎么打开" }, error: { textContent: "" },
    key: { value: key }, "key-form": { addEventListener(k, fn) { this["on" + k] = fn; } } };
  const window = { addEventListener(k, fn) { this["on" + k] = fn; } }, root = { className: "" }, seen = [];  // seen：每一步时整页的样子
  const context = vm.createContext({
    window, location: { pathname, hash, replace: (to) => went.push(to) }, history: { replaceState: (a, b, to) => history.push(to) }, AbortSignal,
    document: { documentElement: root, getElementById: (id) => { assert.ok(inBody, "<head> 里还没有 " + id); return boxes[id]; } },
    fetch: async (to, opts) => { calls.push([opts.method, to, JSON.parse(opts.body)]); seen.push(root.className); if (!answer) throw new TypeError("Failed to fetch"); return answer; },
  });
  let inBody = false;
  const [head, body] = Array.from(source.matchAll(/<script>([\s\S]*?)<\/script>/g), (m) => m[1]);
  vm.runInContext(head, context);
  seen.push(root.className);
  inBody = true;
  vm.runInContext(body, context);
  if (key !== undefined) boxes["key-form"].onsubmit({ preventDefault() {} });
  await new Promise(setImmediate);
  seen.push(root.className);
  return { calls, went, history, seen, error: boxes.error.textContent, how: boxes.how.textContent, left: boxes.key.value };
}

test("登录页：带登录码时从一开始就只有「正在登录…」，没登录成才显示整页和输入框；没有登录码时直接显示整页（T-139）", async () => {
  const refuse = { ok: false, status: 401, json: async () => ({ error: "登录链接无效" }) };
  assert.deepEqual((await loginPage("/login#nxc_1", { ok: true })).seen, ["signing", "signing", "signing"]);  // 登录成功：直到打开看板都不闪出整页
  for (const answer of [refuse, undefined]) assert.deepEqual((await loginPage("/login#nxc_1", answer)).seen, ["signing", "signing", ""]);  // 失效，或者连不上
  for (const url of ["/login", "/", "/#tasks"]) assert.deepEqual((await loginPage(url)).seen, ["", ""], url);
  assert.deepEqual((await loginPage("/login", refuse, "nxk_1")).seen, ["", "", ""]);  // 输入密钥时整页一直在
  // 整页的样子由样式决定：signing 时 main 里只剩 #busy；脚本在 <head> 里，先于输入框
  assert.match(source, /#busy, \.signing main > \* \{ display: none; \}\s*\.signing main > #busy \{ display: block;/);
  assert.match(source, /<p id="busy"[^>]*>正在登录…<\/p>/);
  assert.ok(source.indexOf("signing(!!codeInUrl())") < source.indexOf("</head>"));
  const main = source.slice(source.indexOf("<main>"), source.indexOf("</main>"));
  assert.ok(main.includes('<input id="key"') && main.includes('id="busy"'));
});

test("登录页：输入专用密钥登录；密钥不留在输入框里，写错时写明原因，空着不提交", async () => {
  const ok = await loginPage("/#tasks", { ok: true }, "  nxk_1 ");
  assert.deepEqual([ok.calls, ok.went, ok.left], [[["POST", "/login", { key: "nxk_1" }]], ["/"], ""]);
  const bad = await loginPage("/login", { ok: false, status: 401, json: async () => ({ error: "密钥无效或已经作废" }) }, "nxk_2");
  assert.deepEqual([bad.went, bad.error, bad.how, bad.left], [[], "密钥无效或已经作废", "怎么打开", ""]);
  assert.deepEqual((await loginPage("/login", { ok: true }, "  ")).calls, []);
  assert.match(source, /<input id="key" type="password" autocomplete="off"/);
});

test("登录页：带登录码时自动登录并打开看板，登录码从地址栏去掉；没有登录码时只显示说明", async () => {
  const ok = await loginPage("/login#nxc_1", { ok: true });
  assert.deepEqual([ok.calls, ok.went, ok.history, ok.error], [[["POST", "/login", { code: "nxc_1" }]], ["/"], ["/login"], ""]);
  for (const url of ["/login", "/", "/#tasks", "/p/shop/#settings"]) assert.deepEqual((await loginPage(url)).calls, [], url);
  const bad = await loginPage("/login#nxc_1", { ok: false, status: 401, json: async () => ({ error: "登录链接无效" }) });
  assert.deepEqual([bad.went, bad.error, bad.how], [[], "登录链接无效", "怎么打开"]);
  assert.match((await loginPage("/login#nxc_1")).error, /连不上看板/);
  assert.doesNotMatch(source, /https?:\/\/|innerHTML|<script[^>]+src/);
});
