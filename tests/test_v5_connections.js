// node --test tests/test_v5_connections.js
// T-094 页面开多了也能立即停止：看不见的标签页放掉事件流，发桌面通知的那个留一条；立即停止不受其他操作影响；写操作超时不说成失败、不重发。
"use strict";
const assert = require("node:assert/strict");
const vm = require("node:vm");
const { test } = require("node:test");
const { page, chat, chatTr } = require("./v5_dom");

// ---------- 事件流：隐藏时关闭，显示时重连补读 ----------

const IDLE = { enabled: true, owner: true, halt: "", tasks: {}, tests: {}, running: null, interrupted: null, runs: 0, daily_runs: 9, max_rounds: 3 };
const task = (id, status = "approve") => ({ id, key: "T-00" + id, title: "任务" + id, status });

function site(world) {  // world：各项目现在的任务（"" 是总入口）
  return async (url) => {
    if (url.startsWith("/api/hub/")) return { status: 200, data: { hub: { name: "cgm", path: "F:\\CGM" }, error: "",
      projects: Object.keys(world).filter(Boolean).map((name) => ({ name, path: "F:\\" + name, status: "running", label: "运行中", reason: "" })) } };
    const [, name = "", path] = /^(?:\/p\/([a-z]+))?(\/.*)$/.exec(url);
    if (path === "/api/state") return { status: 200, data: { project_name: name || "CGM", agents: [], in_flight: null, tasks: world[name] } };
    if (path === "/api/auto/state") return { status: 200, data: IDLE };
    if (path.startsWith("/api/chat/state")) return { status: 200, data: { group: "main", groups: [], members: [] } };
    return { status: 200, data: {} };
  };
}
const reads = (ui, url = "/api/state") => ui.calls.filter((c) => c[1] === url).length;

test("隐藏时关闭事件流，显示时马上重连，由 hello 补读一次，隐藏期间的变化都看得到", async () => {
  const world = { "": [] }, ui = page("", undefined, false);
  await ui.boot(site(world));
  await ui.message("hello");
  assert.deepEqual([ui.live(), ui.sources.length, reads(ui)], [1, 1, 1]);
  await ui.setVisible(false);
  assert.equal(ui.live(), 0);
  await ui.elapse(5000);
  assert.deepEqual([ui.live(), reads(ui)], [0, 1]);  // 隐藏着不重连、不读
  world[""] = [task(1)];
  await ui.setVisible(true);
  assert.deepEqual([ui.live(), ui.sources.length], [1, 2]);
  await ui.message("hello");
  await ui.elapse(2000);
  assert.equal(reads(ui), 2);  // 只补读一次
  assert.match(ui.text(ui.boxes.attention), /T-001/);
});

test("显示后连不上事件流也补读：报错就马上读，没有回应就等 2 秒读", async () => {
  for (const fail of [(ui) => ui.streamError(true), (ui) => ui.streamError(), (ui) => ui.elapse(2000)]) {
    const ui = page("", undefined, false);
    await ui.boot(site({ "": [] }));
    await ui.message("hello");
    await ui.setVisible(false);
    await ui.setVisible(true);
    await fail(ui);
    await ui.elapse(2000);
    assert.equal(reads(ui), 2);
  }
});

test("被拒绝后等着重连时隐藏：不再重连；一显示就连，不用等满 5 秒，也不会连出两条", async () => {
  const ui = page("", undefined, false);
  await ui.boot(site({ "": [] }));
  await ui.streamError(true);
  await ui.setVisible(false);
  await ui.elapse(5000);
  assert.equal(ui.sources.length, 1);
  await ui.setVisible(true);
  assert.equal(ui.sources.length, 2);
  await ui.streamError(true);
  await ui.setVisible(false);
  await ui.setVisible(true);
  await ui.elapse(5000);
  assert.deepEqual([ui.sources.length, ui.live()], [3, 1]);
});

test("在后台打开的标签页不占事件流，照常读一次；切过来才连", async () => {
  const ui = page("", undefined, false);
  ui.run("document.hidden = true");
  await ui.boot(site({ "": [] }));
  await ui.elapse(2000);
  assert.deepEqual([ui.sources.length, reads(ui)], [0, 1]);
  await ui.setVisible(true);
  assert.equal(ui.live(), 1);
});

// ---------- 桌面通知的标签页 ----------

function browser() {  // 几个标签页共用的通知、锁和存储
  const sent = [], queue = [], data = new Map([["nexus:v5:notice", "on"]]);
  class Notification {
    static permission = "granted";
    constructor(title) { sent.push(title); }
  }
  let held = false;
  function next() {
    if (held || !queue.length) return;
    held = true;
    const { run, resolve } = queue.shift();
    Promise.resolve(run()).then(() => { held = false; resolve(); next(); });
  }
  return { Notification, titles: () => sent.splice(0),
    locks: { request: (name, run) => new Promise((resolve) => { queue.push({ run, resolve }); setImmediate(next); }) },
    storage: { getItem: (k) => data.get(k) ?? null, setItem: (k, v) => { data.set(k, String(v)); }, removeItem: (k) => { data.delete(k); } } };
}
async function openTab(world, b) {
  const ui = page("", b.storage, false, undefined, "/", { Notification: b.Notification, locks: b.locks });
  ui.run("document.hasFocus = () => false");
  await ui.boot(site(world));
  await ui.message("hello");
  const changed = async () => { if (ui.live()) await ui.message("changed"); await ui.elapse(10000); };  // 没有事件流的标签页收不到变化，只有原来的定时读取
  const close = async () => { ui.run("lead.release(); lead = null; watching = () => false; stream?.close(); stream = null;"); await ui.flush(); };  // 关掉标签页时浏览器放开锁和连接
  return { ...ui, changed, close };
}

test("开着桌面通知：都隐藏时只有发通知的那个标签页留一条事件流，照常发，只发一次", async () => {
  const b = browser(), world = { "": [], shop: [] }, tabs = [];
  for (let i = 0; i < 3; i++) tabs.push(await openTab(world, b));
  for (const t of tabs) await t.setVisible(false);
  assert.deepEqual(tabs.map((t) => t.live()), [1, 0, 0]);
  world[""] = [task(1)];
  world.shop = [task(2)];
  for (const t of tabs) await t.changed();
  assert.deepEqual(b.titles().sort(), ["CGM · T-001 · 等你确认", "shop · T-002 · 等你确认"]);
  await tabs[0].setVisible(true);  // 一直连着，切回来不用重连
  assert.equal(tabs[0].sources.length, 1);
});

test("通知转给另一个隐藏的标签页：它重新连上一条；上一个发过的不重复，换手期间新出现的不漏", async () => {
  const b = browser(), world = { "": [], shop: [] }, one = await openTab(world, b), two = await openTab(world, b);
  await one.setVisible(false);
  await two.setVisible(false);
  world[""] = [task(1)];
  await one.changed();
  assert.deepEqual(b.titles(), ["CGM · T-001 · 等你确认"]);
  world[""] = [task(1), task(3)];  // 上一个还没来得及读到就关了
  await one.close();
  assert.equal(two.live(), 1);
  await two.message("hello");
  assert.deepEqual(b.titles(), ["CGM · T-003 · 等你确认"]);
  await two.changed();
  assert.deepEqual(b.titles(), []);
});

test("以前留下的记录不算换手：重新打开看板时已经有的事项不补发", async () => {
  const b = browser(), world = { "": [task(1)] };
  b.storage.setItem("nexus:v5:told", JSON.stringify({ at: Date.now() - 60000, told: { "": [] } }));
  const ui = await openTab(world, b);
  await ui.changed();
  assert.deepEqual(b.titles(), []);
  world[""] = [task(1), task(2)];
  await ui.changed();
  assert.deepEqual(b.titles(), ["CGM · T-002 · 等你确认"]);
});

test("隐藏的标签页里关掉桌面通知后，不再留事件流", async () => {
  const b = browser(), ui = await openTab({ "": [] }, b);
  await ui.setVisible(false);
  assert.equal(ui.live(), 1);
  b.storage.setItem("nexus:v5:notice", "off");
  ui.run('window.onstorage({ key: "nexus:v5:notice" })');
  assert.equal(ui.live(), 0);
});

// ---------- 群聊的事件流 ----------

function between(from, to) {
  const start = chat.indexOf(from), end = chat.indexOf(to, start);
  assert.ok(start >= 0 && end > start, from);
  return chat.slice(start, end);
}
function chatStream(hidden = false) {
  const streams = [], ids = {}, document = { hidden, addEventListener(k, fn) { this["on" + k] = fn; } };
  let timers = [], id = 0, reads = 0;
  vm.runInNewContext(chatTr + between("// ---------- 事件流 ----------", "\n// 消息区宽度变化"), {
    api: {},  // 页面里是 api()，这里只用到它的 expired 标记（T-134）
    document, location: { port: "8765" }, q: (path) => path, $: (key) => ids[key] ||= {}, refresh() { reads++; },
    setTimeout(fn, ms) { timers.push({ id: ++id, fn, ms }); return id; }, clearTimeout(t) { timers = timers.filter((x) => x.id !== t); },
    EventSource: class { static CLOSED = 2; readyState = 1; constructor() { streams.push(this); } close() { this.readyState = 2; } },
  });
  return { streams, ids, reads: () => reads, live: () => streams.filter((s) => s.readyState !== 2).length,
    visible(on) { document.hidden = !on; document.onvisibilitychange(); },
    refuse() { streams.at(-1).readyState = 2; streams.at(-1).onerror(); },
    elapse(ms) { const due = timers.filter((t) => t.ms <= ms); timers = timers.filter((t) => t.ms > ms); due.forEach((t) => t.fn()); } };
}

test("群聊：隐藏时关闭事件流，显示时重连并补读一次", () => {
  const ui = chatStream();
  ui.streams[0].onmessage();
  ui.visible(false);
  assert.deepEqual([ui.live(), ui.reads()], [0, 1]);
  ui.visible(true);
  assert.deepEqual([ui.live(), ui.streams.length], [1, 2]);
  ui.streams[1].onmessage();
  ui.elapse(2000);
  assert.equal(ui.reads(), 2);
  ui.visible(false);
  ui.visible(true);
  ui.elapse(2000);  // hello 没来
  assert.equal(ui.reads(), 3);
  assert.equal(chatStream(true).streams.length, 0);  // 在后台打开的先不连
});

test("群聊：被服务端拒绝后 5 秒重连；隐藏着不重连；普通断线由浏览器自己重连", () => {
  const ui = chatStream();
  ui.refuse();
  assert.equal(ui.ids.conn.textContent, "连接断开，正在重连…");
  ui.elapse(4000);
  assert.equal(ui.streams.length, 1);
  ui.elapse(5000);
  assert.equal(ui.streams.length, 2);
  ui.streams[1].readyState = 0;
  ui.streams[1].onerror();
  ui.elapse(5000);
  assert.equal(ui.streams.length, 2);
  ui.refuse();
  ui.visible(false);
  ui.elapse(5000);
  assert.deepEqual([ui.streams.length, ui.live()], [2, 0]);
});

// ---------- 立即停止不受其他操作影响 ----------

const commit = { message: "说明", files: [], problems: [] };
const pushPreview = { branch: "dev", remote: "origin", upstream: "dev", ahead: 2, visibility: "private", target: "t", commits: [], files: [], problems: [] };
const stops = (ui) => ui.calls.filter((c) => c[1] === "/api/auto/stop").length;
function ready() { const ui = page(); ui.show("approve", { ...IDLE, tasks: {} }); return ui; }

test("其他操作还没返回时：确认框里有「立即停止」，打开、确认都有效；操作完成时只关自己的确认框", async () => {
  const ui = ready(), b = ui.boxes;
  ui.reply(commit);
  await ui.click("提交并完成");
  b["commit-tests"].check();
  const row = () => b["commit-dialog"].children.at(-1);
  assert.ok(row().hidden);  // 平时不显示
  const done = ui.hold(), pending = b["commit-ok"].click();
  assert.ok(!row().hidden);
  ui.buttons(row())[0].click();
  assert.equal(ui.topDialog(), "stop-dialog");
  await done({ commit: "1234567890" });
  await pending;
  assert.ok(!b["commit-dialog"].open && b["stop-dialog"].open);
  ui.reply();
  await b["stop-ok"].click();
  assert.equal(stops(ui), 1);
  assert.ok(!b["stop-dialog"].open);

  const other = ready();  // 没有确认框的操作进行中：停止先完成，不影响那个操作
  const resume = other.hold();
  const sent = other.run('postAction("/api/auto/tasks/T-007/resume", {}, () => "已继续", "继续失败")');
  other.boxes["auto-stop"].click();
  other.reply();
  await other.boxes["stop-ok"].click();
  assert.equal(stops(other), 1);
  await resume();
  await sent;
  assert.equal(other.boxes.toast.textContent, "已继续");
});

test("提交或推送的预览还在读取时能停止；预览回来后它的确认框不盖住停止的", async () => {
  for (const [start, reply, dialog] of [[(ui) => ui.click("提交并完成"), commit, "commit-dialog"], [(ui) => ui.boxes["push-btn"].click(), pushPreview, "push-dialog"]]) {
    for (const first of ["停止", "预览"]) {
      const ui = ready(), b = ui.boxes, answer = ui.hold(), pending = start(ui);
      b["auto-stop"].click();
      assert.equal(ui.topDialog(), "stop-dialog");
      if (first === "预览") {
        await answer(reply);
        await pending;
        assert.ok(b[dialog].open);
        assert.equal(ui.topDialog(), "stop-dialog");
        assert.equal(ui.focused().id, "stop-cancel");
      }
      ui.reply();
      await b["stop-ok"].click();
      assert.equal(stops(ui), 1, dialog + first);
      assert.ok(!b["stop-dialog"].open);
      if (first === "停止") { await answer(reply); await pending; }
      assert.ok(b[dialog].open);
    }
  }
});

test("确认框被浏览器强制关闭后状态清掉：立即停止和其他确认框都能再打开、发出请求", async () => {
  const ui = ready(), b = ui.boxes;
  for (let i = 1; i <= 2; i++) {
    b["auto-stop"].click();
    b["stop-dialog"].close();
    ui.click("打回");
    b["reason-dialog"].close();
    assert.equal(ui.run("confirmation"), null);
    b["auto-stop"].click();
    ui.reply();
    await b["stop-ok"].click();
    assert.equal(stops(ui), i);
  }
  ui.click("打回");
  const answer = ui.hold(), pending = b["reason-ok"].click();
  b["reason-dialog"].close();  // 等结果时被强制关闭：失败原因写在任务操作旁边，不会没有下文
  await answer({ error: "状态变了" }, 400);
  await pending;
  assert.match(b["task-error"].textContent, /操作失败：状态变了/);
  ui.click("打回");
  assert.ok(b["reason-dialog"].open && !b["reason-ok"].disabled);
});

// ---------- 超时 ----------

test("写操作的时限：立即停止 5 秒，提交、推送、测试等 600 秒，其余 15 秒；读取不加", async () => {
  const ui = page(), limit = (path) => ui.run(`writeLimit(${JSON.stringify(path)})`);
  assert.equal(limit("/api/auto/stop"), 5);
  for (const path of ["/api/tasks/7/commit", "/api/tasks/7/done", "/api/push", "/api/auto/tasks/T-007/test", "/api/auto/check/clean", "/api/chat/groups", "/api/chat/groups?group=g"]) assert.equal(limit(path), 600, path);
  for (const path of ["/api/auto/on", "/api/auto/off", "/api/tasks/7/reject", "/api/auto/tasks", "/api/auto/tasks/T-007/start", "/api/agents/claude"]) assert.equal(limit(path), 15, path);
  const read = ui.hold(), pending = ui.run('api("/api/state")');
  await ui.expire(Infinity);
  await read({ ok: 1 });
  assert.equal((await pending).ok, 1);
});

test("立即停止 5 秒没有回应：写「没有收到结果」、提示关掉多余的标签页，重新读取状态，不自动重发，可以再点", async () => {
  const ui = ready(), b = ui.boxes;
  b["auto-stop"].click();
  ui.hold();
  const pending = b["stop-ok"].click();
  assert.ok(b["stop-ok"].disabled);
  await ui.expire(4999);
  assert.equal(b["stop-error"].textContent, "");
  await ui.expire(5000);
  await pending;
  assert.match(b["stop-error"].textContent, /没有收到结果.*关掉多余的/);
  assert.doesNotMatch(b["stop-error"].textContent, /失败/);
  assert.deepEqual([stops(ui), ui.refreshes(), b["stop-dialog"].open], [1, 1, true]);
  ui.reply();
  await b["stop-ok"].click();
  assert.deepEqual([stops(ui), b["stop-dialog"].open, b.toast.textContent], [2, false, "已立即停止"]);
  b["auto-stop"].click();
  ui.reply({ error: "任务库忙" }, 500);
  await b["stop-ok"].click();
  assert.equal(b["stop-error"].textContent, "停止失败：任务库忙");  // 明确收到的失败照旧
});

test("其他写操作超时：不说成失败，重新读取一次，不自动重发；回应只收到一半也算没有收到", async () => {
  const ui = ready(), b = ui.boxes;
  ui.click("打回");
  ui.reply(new Promise(() => {}));  // 收到了状态码，正文一直没来
  const pending = b["reason-ok"].click();
  await ui.flush();  // 先开始读正文，再到点
  await ui.expire(15000);
  await pending;
  assert.match(b["reason-error"].textContent, /^没有收到结果（等了 15 秒）/);
  assert.doesNotMatch(b["reason-error"].textContent, /失败/);
  assert.deepEqual([ui.calls.length, ui.refreshes(), b["reason-dialog"].open, b["reason-ok"].disabled], [1, 1, true, false]);

  ui.reply(commit);
  b["reason-cancel"].click();
  await ui.click("提交并完成");
  b["commit-tests"].check();
  const answer = ui.hold(), slow = b["commit-ok"].click();
  await ui.expire(180000);  // 本来就慢的，三分钟还在等
  assert.ok(b["commit-ok"].disabled);
  await answer({ commit: "1234567890" });
  await slow;
  assert.match(b.toast.textContent, /已提交/);
});

test("新建任务、自动流转开关、标记限流、新建会话超时也都写「没有收到结果」并重新读取", async () => {
  const ui = ready(), b = ui.boxes;
  ui.hold();
  let pending = b.newtask.onsubmit({ preventDefault() {} });
  await ui.expire(15000);
  await pending;
  assert.match(b["nt-error"].textContent, /^没有收到结果/);
  assert.equal(ui.refreshes(), 1);
  ui.hold();
  pending = b["auto-switch"].click();
  await ui.expire(15000);
  await pending;
  assert.match(ui.run("autoError.textContent"), /没有收到结果/);
  assert.equal(ui.refreshes(), 2);
  ui.run('S.agents = [{ name: "claude" }]; renderQuotaSettings()');
  const quota = ui.run("quotaItems[0].node");
  ui.buttons(quota).find((x) => ui.text(x) === "标记限流").click();
  ui.hold();
  pending = ui.buttons(quota).find((x) => ui.text(x) === "保存").click();
  await ui.expire(15000);
  await pending;
  assert.match(ui.text(quota), /没有收到结果/);
  assert.doesNotMatch(ui.text(quota), /失败/);
  assert.equal(ui.refreshes(), 3);
  ui.run('C = { group: "main", groups: [], members: [] }; group = "main"; askNewSession("project")');
  b["session-name"].value = "讨论";
  b["session-name"].oninput();
  ui.hold();
  ui.reply({ group: "main", groups: [], members: [] });
  pending = b["session-ok"].click();
  await ui.expire(600000);
  await pending;
  assert.match(b["session-error"].textContent, /^没有收到结果/);
  assert.match(ui.calls.at(-1)[1], /^\/api\/chat\/state/);  // 重新读取会话列表
  assert.equal(ui.calls.filter((c) => c[0] === "POST").length, 4);  // 每个操作只发过一次
});

test("群聊的写操作超时：写「没有收到结果」，重新读取，不重发；读取不加时限", async () => {
  const calls = [], limits = [];
  let reads = 0;
  const context = vm.createContext({ q: (p) => p, local: (p) => p, refresh() { reads++; },
    AbortSignal: { timeout(ms) { const c = new AbortController(); limits.push([ms, c]); return c.signal; } },
    fetch: (url, opts) => { calls.push(url); return new Promise((_, reject) => opts.signal?.addEventListener("abort", () => reject(opts.signal.reason))); } });
  vm.runInContext(chatTr + between("function writeLimit(", "// ---------- 消息 ----------"), context);
  const run = (code) => vm.runInContext(code, context);
  for (const [code, ms] of [['api("/api/chat/messages", { text: "x" })', 15000], ['api("/api/chat/groups", undefined, "DELETE", "g")', 600000],
      ['api("/api/chat/messages/3/create_project", {})', 600000]]) {
    const pending = run(code), [limit, control] = limits.pop();
    assert.equal(limit, ms);
    control.abort();
    await assert.rejects(pending, (e) => /^没有收到结果/.test(e.message) && !/失败/.test(e.message));
  }
  assert.deepEqual([calls.length, reads], [3, 3]);
  run('api("/api/chat/state?after=0")');
  assert.equal(limits.length, 0);
});
