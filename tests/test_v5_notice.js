// node --test tests/test_v5_notice.js
// T-090 桌面通知：四种情况、等测试结束、已存在的不补发、解除后重新通知、多个标签页只发一次、看板在最前面不弹；点击打开对应任务；
// 不支持通知、权限被拒、存储不可用时页面照常可用。
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { page } = require("./v5_dom");

const KEY = "nexus:v5:notice";
const SECRET = "agent 写的原因 <b>x</b>";

function store(initial = {}) {
  const data = new Map(Object.entries(initial));
  return { getItem: (k) => data.get(k) ?? null, setItem: (k, v) => { data.set(k, String(v)); }, removeItem: (k) => { data.delete(k); } };
}

function browser({ permission = "granted", answer = "granted" } = {}) {  // 几个标签页共用的浏览器：通知、标签页之间的锁、权限
  const sent = [], queue = [];
  class Notification {
    static permission = permission;
    static asked = 0;
    static async requestPermission() { Notification.asked++; if (Notification.permission === "default") Notification.permission = answer; return Notification.permission; }
    constructor(title, options) { Object.assign(this, { title, ...options }); sent.push(this); }
    close() { this.closed = true; }
  }
  let held = false;
  function next() {
    if (held || !queue.length) return;
    held = true;
    const { run, resolve } = queue.shift();
    Promise.resolve(run()).then(() => { held = false; resolve(); next(); });
  }
  const locks = { request: (name, run) => new Promise((resolve) => { queue.push({ run, resolve }); setImmediate(next); }) };
  return { sent, Notification, locks, titles: () => sent.splice(0).map((n) => n.title) };
}

const task = (id, status, title = "任务" + id) => ({ id, key: "T-" + String(id).padStart(3, "0"), title, status });
const IDLE = { enabled: true, owner: true, halt: "", tasks: {}, tests: {}, running: null, interrupted: null, runs: 0, daily_runs: 9, max_rounds: 3 };

// 打开一个标签页。world：各项目现在的状态（"" 是总入口），改了以后调用 read() 读一遍
async function open(world, b, { hash = "", saved = { [KEY]: "on" }, storage = store(saved), pathname = "/", focus = false, hub = true } = {}) {
  const opened = [], focused = [];
  const ui = page(hash, storage, false, undefined, pathname, { Notification: b.Notification, locks: b.locks, focus: () => focused.push(1),
    open(url, name) { const tab = { url, name, focus() { this.front = true; } }; opened.push(tab); return tab; } });
  const front = (on) => ui.run(`document.hasFocus = () => ${on}`);
  front(focus);
  const serve = async (url) => {
    if (url.startsWith("/api/hub/")) return hub ? { status: 200, data: { hub: { name: "cgm", path: "F:\\CGM" }, error: "",
      projects: [...Object.keys(world).filter(Boolean).map((name) => ({ name, path: "F:\\" + name, status: "running", label: "运行中", reason: "" })),
        { name: "off", path: "F:\\off", status: "stopped", label: "已停止", reason: "" }] } } : { status: 404, data: {} };
    const [, name = "", path] = /^(?:\/p\/([a-z]+))?(\/.*)$/.exec(url), at = world[name];
    if (at.down) return { status: 503, data: { error: "没有回应" } };
    if (path === "/api/state") return { status: 200, data: { project_name: name || "CGM", agents: [], in_flight: null, tasks: at.tasks || [], asks: at.asks } };
    if (path === "/api/auto/state") return { status: 200, data: at.autos?.length ? at.autos.shift() : { ...IDLE, ...at.auto } };
    if (path.startsWith("/api/chat/state")) return { status: 200, data: { group: "main", groups: [], members: [] } };
    return { status: 200, data: {} };
  };
  await ui.boot(serve);
  await ui.message("hello");
  await ui.flush();
  const read = async () => { await ui.message("changed"); await ui.elapse(10000); await ui.flush(); };
  const box = () => Array.from(ui.boxes["settings-sections"].children).find((n) => ui.text(n).startsWith("桌面通知"));
  const button = (label) => ui.buttons(box()).find((x) => ui.text(x) === label || x["aria-label"] === label);
  return { ...ui, read, front, opened, windowFocused: focused, storage, box, button };
}

// ---------- 四种情况 ----------

test("四种情况新出现时各通知一次，总入口和其他在运行的项目都覆盖；只有项目名、任务号、标题和固定文字", async () => {
  for (const [name, shown] of [["", "CGM"], ["shop", "shop"]]) {
    const cases = [
      [{ tasks: [task(1, "approve")] }, `${shown} · T-001 · 等你确认`, "任务1"],
      [{ tasks: [task(1, "todo")], auto: { tasks: { "T-001": { rounds: 1, paused: SECRET, done: false } } } }, `${shown} · T-001 · 任务已暂停`, "任务1"],
      [{ tasks: [task(1, "doing")], auto: { interrupted: "T-001", interruption: { agent: "codex", since: "" } } }, `${shown} · T-001 · 任务已中断`, "任务1"],
      [{ tasks: [task(1, "doing")], auto: { enabled: false, halt: SECRET } }, `${shown} · 自动流转已停下`, ""],
    ];
    for (const [next, title, body] of cases) {
      const b = browser(), world = { "": {}, shop: {} };
      const ui = await open(world, b, { hash: "#git" });  // 不在工作台也读其他项目
      assert.deepEqual(b.titles(), []);
      world[name] = next;
      await ui.read();
      assert.deepEqual(b.sent.map((n) => [n.title, n.body]), [[title, body]]);
      assert.doesNotMatch(JSON.stringify(b.sent), /agent 写的/);
      await ui.read();
      await ui.read();
      assert.equal(b.sent.length, 1, title);  // 同一件事只通知一次
    }
  }
});

test("专用密钥没做成、等你确认的事（T-136）：出现时通知一次，忽略后又来再通知；点开到「去处理」的地方，不发请求", async () => {
  const ask = (id, action, name, key) => ({ id, via: "Jarvis", action, name, task: key, missing: "只有本人能做", at: "2026-12-29T01:00:00+00:00" });
  const b = browser(), world = { "": {}, shop: {} }, ui = await open(world, b, { hash: "#git" });
  world.shop = { tasks: [task(1, "todo")], asks: [ask(4, "commit", "提交并完成", "T-001"), ask(5, "push", "推送", null)] };
  await ui.read();
  await ui.read();
  assert.deepEqual(b.sent.map((n) => [n.title, n.body]), [["shop · T-001 · Jarvis 请求「提交并完成」，等你确认", "任务1"], ["shop · Jarvis 请求「推送」，等你确认", ""]]);
  for (const n of b.sent) n.onclick();
  assert.deepEqual(ui.opened.map((t) => t.url), ["/p/shop/#ask/commit/T-001", "/p/shop/#ask/push"]);
  assert.ok(ui.calls.every((c) => c[0] === "GET"));
  b.titles();
  world.shop = {};
  await ui.read();
  world.shop = { asks: [ask(6, "push", "推送", null)] };
  await ui.read();
  assert.deepEqual(b.titles(), ["shop · Jarvis 请求「推送」，等你确认"]);
});

test("不算的情况：没有配置自动流转、已完成任务以前的暂停记录、没在运行的项目", async () => {
  const b = browser(), world = { "": {}, shop: {} }, ui = await open(world, b);
  world[""] = { auto: { enabled: false, halt: "未配置自动流转" } };
  world.shop = { tasks: [task(1, "done")], auto: { tasks: { "T-001": { rounds: 1, paused: "旧", done: true } } } };
  await ui.read();
  assert.deepEqual(b.titles(), []);
  assert.ok(!ui.calls.some((c) => c[1].startsWith("/p/off/")));
});

// ---------- 全量测试 ----------

test("配置了全量测试：没有结果、正在测试都不通知，测试结束才通知；通知过以后重跑测试不再通知一次", async () => {
  for (const name of ["", "shop"]) {
    const b = browser(), world = { "": {}, shop: {} }, ui = await open(world, b);
    const step = async (tests, running = null) => { world[name] = { tasks: [task(2, "approve")], auto: { tests, running } }; await ui.read(); return b.titles(); };
    const testing = { task: "T-002", role: "test", agent: "nexus", since: "", round: 1 }, passed = { passed: 3, seconds: 1, stale: false };
    assert.deepEqual(await step({ "T-002": null }), []);
    assert.deepEqual(await step({ "T-002": null }, testing), []);
    assert.deepEqual(await step({ "T-002": passed }), [`${name || "CGM"} · T-002 · 等你确认`]);
    assert.deepEqual(await step({ "T-002": passed }, testing), []);
    assert.deepEqual(await step({ "T-002": passed }), []);
  }
});

test("测试没跑成：任务会被暂停，只通知暂停", async () => {
  const b = browser(), world = { "": {} }, ui = await open(world, b);
  world[""] = { tasks: [task(2, "approve")], auto: { tests: { "T-002": null }, tasks: { "T-002": { rounds: 1, paused: "全量测试超时", done: false } } } };
  await ui.read();
  assert.deepEqual(b.titles(), ["CGM · T-002 · 任务已暂停"]);
});

test("任务刚进入待确认、同时读到的自动流转状态还没有测试这一项：再读一次再决定，不抢在测试前通知", async () => {
  const b = browser(), world = { "": {} }, ui = await open(world, b);
  world[""] = { tasks: [task(2, "approve")], autos: [IDLE], auto: { tests: { "T-002": null } } };
  await ui.read();
  assert.deepEqual(b.titles(), []);
  world[""] = { tasks: [task(2, "approve")], auto: { tests: { "T-002": { passed: 1, stale: false } } } };
  await ui.read();
  assert.deepEqual(b.titles(), ["CGM · T-002 · 等你确认"]);
});

// ---------- 不补发、解除后重新通知 ----------

const BUSY = { tasks: [task(1, "approve"), task(2, "todo")], auto: { halt: "停了", interrupted: "T-003", tasks: { "T-002": { rounds: 1, paused: "x", done: false } } } };

test("页面刚打开时、刚打开开关时已经有的事项不补发", async () => {
  const b = browser(), world = { "": { ...BUSY }, shop: { ...BUSY } }, ui = await open(world, b);
  await ui.read();
  assert.deepEqual(b.titles(), []);
  const late = browser({ permission: "default" }), page2 = await open(world, late, { hash: "#settings", saved: {} });
  await page2.button("桌面通知").click();
  await page2.flush();
  await page2.read();
  assert.deepEqual(late.titles(), []);
  world.shop = { ...BUSY, tasks: [...BUSY.tasks, task(4, "approve")] };
  await ui.read();
  await page2.read();
  assert.deepEqual([b.titles(), late.titles()], [["shop · T-004 · 等你确认"], ["shop · T-004 · 等你确认"]]);
});

test("解除后再次出现才重新通知；中间读取失败、后台没读全不算解除", async () => {
  for (const name of ["", "shop"]) {
    const b = browser(), world = { "": {}, shop: {} }, ui = await open(world, b);
    const paused = { tasks: [task(1, "todo")], auto: { tasks: { "T-001": { rounds: 1, paused: "x", done: false } } } }, title = `${name || "CGM"} · T-001 · 任务已暂停`;
    const step = async (at) => { world[name] = at; await ui.read(); return b.titles(); };
    assert.deepEqual(await step(paused), [title]);
    assert.deepEqual(await step({ down: true }), []);
    assert.deepEqual(await step(paused), []);
    assert.deepEqual(await step({ tasks: [task(1, "todo")] }), []);
    assert.deepEqual(await step(paused), [title]);
    const cut = { tasks: [task(1, "doing")], auto: { interrupted: "T-001" } }, { interrupted, tests, ...partial } = IDLE;
    assert.deepEqual(await step(cut), [`${name || "CGM"} · T-001 · 任务已中断`]);
    assert.deepEqual(await step({ tasks: cut.tasks, autos: [{ ...partial, start_error: "database is locked" }] }), []);
    assert.deepEqual(await step(cut), []);
  }
});

test("总入口的项目列表读取失败后接着读，恢复后照常通知", async () => {
  const b = browser(), world = { "": {}, shop: {} }, ui = await open(world, b, { hash: "#git" });
  ui.run("const realApi = api; api = async (path, ...rest) => { if (path === '/api/hub/projects') throw Error('断开'); return realApi(path, ...rest); }");
  await ui.read();
  ui.run("api = realApi");
  world.shop = { tasks: [task(1, "approve")] };
  await ui.read();
  assert.deepEqual(b.titles(), ["shop · T-001 · 等你确认"]);
});

// ---------- 多个标签页、看板在最前面 ----------

test("开着多个总入口标签页时只发一次；发的那个关掉后换另一个，不补发", async () => {
  const b = browser(), world = { "": {}, shop: {} }, storage = store({ [KEY]: "on" });
  const tabs = [];
  for (let i = 0; i < 3; i++) tabs.push(await open(world, b, { storage }));
  const all = async () => { for (const t of tabs) await t.read(); return b.titles(); };
  world.shop = { tasks: [task(1, "approve")] };
  assert.deepEqual(await all(), ["shop · T-001 · 等你确认"]);
  tabs.shift().run("lead.release(); lead = null; watching = () => false");  // 关掉标签页时浏览器放开它的锁
  assert.deepEqual(await all(), []);
  world[""] = { tasks: [task(5, "approve")] };
  assert.deepEqual(await all(), ["CGM · T-005 · 等你确认"]);
});

test("在一个标签页里关掉，别的标签页跟着停；再打开时跟着恢复", async () => {
  const b = browser(), world = { "": {} }, storage = store({ [KEY]: "on" });
  const one = await open(world, b, { storage, hash: "#settings" }), two = await open(world, b, { storage });
  const told = () => two.run(`window.onstorage({ key: ${JSON.stringify(KEY)} })`);
  await one.button("桌面通知").click();
  told();
  world[""] = { tasks: [task(1, "approve")] };
  await one.read();
  await two.read();
  assert.deepEqual(b.titles(), []);
  await one.button("桌面通知").click();
  told();
  await one.flush();
  world[""] = { tasks: [task(1, "approve"), task(2, "approve")] };
  await one.read();
  await two.read();
  assert.deepEqual(b.titles(), ["CGM · T-002 · 等你确认"]);
});

test("看板正在最前面时不弹，切走以后也不补；在最前面的是别的看板标签页（其他项目的页面）也一样", async () => {
  const b = browser(), world = { "": {}, shop: {} }, storage = store({ [KEY]: "on" });
  const ui = await open(world, b, { storage, focus: true });
  world.shop = { tasks: [task(1, "approve")] };
  await ui.read();
  ui.front(false);
  ui.run("window.onblur()");
  await ui.read();
  assert.deepEqual(b.titles(), []);
  const sub = await open(world, b, { storage, pathname: "/p/shop/", focus: true });
  world.shop = { tasks: [task(1, "approve"), task(2, "approve")] };
  await ui.read();
  assert.deepEqual(b.titles(), []);
  sub.front(false);
  sub.run("window.onblur()");
  world.shop = { tasks: [task(1, "approve"), task(2, "approve"), task(3, "approve")] };
  await ui.read();
  await sub.read();
  assert.deepEqual(b.titles(), ["shop · T-003 · 等你确认"]);
  storage.setItem("nexus:v5:front", "x:" + (Date.now() - 60000));  // 没来得及清掉的旧记录不算
  world.shop = { tasks: [task(4, "approve")] };
  await ui.read();
  assert.deepEqual(b.titles(), ["shop · T-004 · 等你确认"]);
});

test("只由总入口的页面发：其他项目的页面和独立看板不发，设置里写明", async () => {
  for (const [options, words] of [[{ pathname: "/p/shop/" }, /由总入口的页面统一发.*到总入口设置/], [{ hub: false }, /不是总入口，不发桌面通知/]]) {
    const b = browser(), world = { "": {}, shop: {} }, ui = await open(world, b, { hash: "#settings", ...options });
    assert.match(ui.text(ui.box()), words);
    assert.equal(ui.button("桌面通知"), undefined);
    world[""] = world.shop = { tasks: [task(1, "approve")] };
    await ui.read();
    assert.deepEqual(b.titles(), []);
  }
});

// ---------- 点击 ----------

test("点击通知：总入口的任务在本页打开，其他项目的任务在它自己的页面打开，总入口留着；停下的打开自动流转设置", async () => {
  const b = browser(), world = { "": {}, shop: {} }, ui = await open(world, b, { hash: "#git" });
  world[""] = { tasks: [task(7, "approve")], auto: { halt: "停了" } };
  world.shop = { tasks: [task(8, "approve")], auto: { halt: "停了" } };
  await ui.read();
  const click = (title) => { const n = b.sent.find((x) => x.title === title); n.onclick(); assert.ok(n.closed, title); };
  click("CGM · T-007 · 等你确认");
  assert.equal(ui.location.hash, "#tasks/T-007");
  assert.equal(ui.windowFocused.length, 1);
  assert.deepEqual(ui.opened, []);
  click("shop · T-008 · 等你确认");
  assert.deepEqual(ui.opened.map((t) => [t.url, t.name, t.front]), [["/p/shop/#tasks/T-008", "nexus-shop", true]]);
  assert.equal(ui.location.hash, "#tasks/T-007");
  click("CGM · 自动流转已停下");
  assert.equal(ui.location.hash, "#settings/auto");
  click("shop · 自动流转已停下");
  assert.equal(ui.opened[1].url, "/p/shop/#settings/auto");
  ui.run("window.open = () => null");  // 浏览器拦下新标签页：就在本页打开
  click("shop · T-008 · 等你确认");
  assert.equal(ui.location.href, "/p/shop/#tasks/T-008");
});

// ---------- 设置 ----------

test("设置：默认关闭，打开时才申请权限；写明要开着标签页；「发一条试试」；关掉后不再读其他项目", async () => {
  const b = browser({ permission: "default" }), world = { "": {}, shop: {} };
  const ui = await open(world, b, { hash: "#settings", saved: {}, focus: true });
  assert.equal(ui.button("桌面通知")["aria-checked"], "false");
  assert.ok(ui.button("发一条试试").disabled);
  assert.match(ui.text(ui.box()), /已关闭.*至少开着一个总入口的看板标签页/);
  assert.equal(b.Notification.asked, 0);
  await ui.read();
  assert.ok(!ui.calls.some((c) => c[1].startsWith("/p/")));
  await ui.button("桌面通知").click();
  await ui.flush();
  assert.equal(b.Notification.asked, 1);
  assert.equal(ui.storage.getItem(KEY), "on");
  assert.equal(ui.button("桌面通知")["aria-checked"], "true");
  assert.ok(ui.calls.some((c) => c[1] === "/p/shop/api/state"));
  ui.button("发一条试试").click();  // 看板在最前面也发
  assert.deepEqual(b.sent.map((n) => n.title), ["CGM · 测试通知"]);
  b.sent[0].onerror();
  assert.match(ui.text(ui.box()), /没能弹出通知/);
  await ui.button("桌面通知").click();
  assert.equal(ui.button("桌面通知")["aria-checked"], "false");
  await ui.elapse(10000);
  ui.calls.length = 0;
  await ui.read();
  assert.ok(!ui.calls.some((c) => c[1].startsWith("/p/")));
  assert.equal(b.Notification.asked, 1);
  assert.deepEqual(ui.calls.filter((c) => c[0] !== "GET"), []);
});

test("权限被拒：开关不打开，写明怎么重新允许；在浏览器里允许以后可以打开。没有选择时可以再点", async () => {
  const b = browser({ permission: "default", answer: "denied" }), world = { "": {} };
  const ui = await open(world, b, { hash: "#settings", saved: {} });
  await ui.button("桌面通知").click();
  assert.equal(ui.button("桌面通知")["aria-checked"], "false");
  assert.match(ui.text(ui.box()), /已经拒绝.*地址栏左边.*「通知」改成「允许」/);
  assert.equal(ui.storage.getItem(KEY), null);
  world[""] = { tasks: [task(1, "approve")] };
  await ui.read();
  assert.deepEqual(b.titles(), []);
  assert.match(ui.text(ui.boxes.attention), /T-001/);
  b.Notification.permission = "granted";
  await ui.button("桌面通知").click();
  assert.equal(ui.button("桌面通知")["aria-checked"], "true");
  assert.doesNotMatch(ui.text(ui.box()), /已经拒绝/);

  const skip = browser({ permission: "default", answer: "default" }), other = await open({ "": {} }, skip, { hash: "#settings", saved: {} });
  await other.button("桌面通知").click();
  assert.match(other.text(other.box()), /已关闭.*再点一次开关会重新询问/);
});

test("开着的时候权限在浏览器里被收回：停止发送；重新允许后恢复，期间出现的不补发", async () => {
  const b = browser(), world = { "": {} }, ui = await open(world, b, { hash: "#settings" });
  b.Notification.permission = "denied";
  ui.run("syncNotice()");
  assert.match(ui.text(ui.box()), /已关闭.*已经拒绝/);
  world[""] = { tasks: [task(1, "approve")] };
  await ui.read();
  b.Notification.permission = "granted";
  ui.run("window.onfocus()");
  await ui.flush();
  assert.equal(ui.button("桌面通知")["aria-checked"], "true");
  world[""] = { tasks: [task(1, "approve"), task(2, "approve")] };
  await ui.read();
  assert.deepEqual(b.titles(), ["CGM · T-002 · 等你确认"]);
});

test("不支持通知、存储不可用、锁不可用、弹出时报错：页面照常可用，设置里写明原因", async () => {
  const works = async (ui, world) => {
    world[""] = { tasks: [task(1, "approve")] };
    await ui.read();
    assert.match(ui.text(ui.boxes.attention), /T-001 · 待人工确认/);
    ui.navigate("#tasks");
    assert.match(ui.text(ui.boxes["task-groups"]), /T-001/);
  };
  for (const missing of [{ Notification: undefined }, { locks: undefined }]) {
    const world = { "": {} }, ui = await open(world, { ...browser(), ...missing }, { hash: "#settings" });
    assert.match(ui.text(ui.box()), /不支持桌面通知/);
    assert.equal(ui.button("桌面通知"), undefined);
    await works(ui, world);
  }
  const fail = () => { throw Error("拒绝存储"); };
  for (const storage of [undefined, { getItem: fail, setItem: fail, removeItem: fail }]) {
    const b = browser(), world = { "": {} };
    const ui = await open(world, b, storage ? { hash: "#settings", storage } : { hash: "#settings", storage: null });
    await ui.button("桌面通知").click();
    assert.equal(ui.button("桌面通知")["aria-checked"], "false");
    assert.match(ui.text(ui.box()), /不让这个页面保存设置，桌面通知打不开/);
    await works(ui, world);
    assert.deepEqual(b.titles(), []);
  }
  {
    const world = { "": {} }, b = browser();
    const ui = await open(world, { ...b, locks: { request: async () => fail() } }, { hash: "#settings" });
    assert.match(ui.text(ui.box()), /桌面通知发不出来/);
    await works(ui, world);
    assert.deepEqual(b.titles(), []);
  }
  {
    const world = { "": {} };
    class Notification { static permission = "granted"; constructor() { fail(); } }
    const ui = await open(world, { ...browser(), Notification }, { hash: "#settings" });
    ui.button("发一条试试").click();
    assert.match(ui.text(ui.box()), /没能弹出通知/);
    await works(ui, world);
  }
});
