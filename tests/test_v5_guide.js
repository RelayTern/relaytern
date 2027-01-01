// node --test tests/test_v5_guide.js
// T-147 首次使用向导：什么时候自动显示、跳过以后从设置里打开；四步的完成与否都来自接口的真实状态；第 4 步打开填好的任务表单。
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { page, storage } = require("./v5_dom");

const KEY = "nexus:v5:guide", payload = "<img src=x onerror=alert(1)>";
const NAMES = ["Git 命令", "Claude Code", "Claude Code 登录", "Codex CLI", "Codex CLI 登录", "Antigravity CLI", "Antigravity CLI 登录", "跨厂商评审"];
function doctor(bad = {}, ok = !Object.keys(bad).length) {  // bad：没通过的几项 → [状态, 说明]
  return { running: false, result: { ok, text: ok ? "结论：可以用 RelayTern。" : "结论：现在还不能用 RelayTern。", at: "2026-12-29T00:00:00+00:00",
    items: NAMES.map((name) => ({ name, state: bad[name]?.[0] || "通过", text: bad[name]?.[1] || "正常" })) } };
}
const NEVER = { running: false, result: null };
const LABEL = { running: "运行中", stopped: "已停止", starting: "启动中", unattached: "未接入" };
const project = (name, status = "running", path = `F:\\work\\${name}`) => ({ name, path, status, label: LABEL[status], reason: "" });

// 按真实顺序打开总入口。world 是后台现在的状态，测试改了它再让页面重新读
async function open(world = {}, { hash = "", saved, pathname = "/" } = {}) {
  world = { projects: [], doctor: NEVER, tasks: {}, me: null, error: "", posts: {}, ready: { problems: [], enabled: true }, ...world };
  const store = storage("dark");
  if (saved) store.setItem(KEY, JSON.stringify(saved));
  const ui = page(hash, store, false, undefined, pathname);
  await ui.boot(async (url) => {
    const sub = /^\/p\/([^/]+)\/api\/state$/.exec(url)?.[1];
    if (world.posts[url]) return world.posts[url]();
    if (url === "/api/hub/projects") return { status: 200, data: { hub: { name: "cgm", path: "F:\\CGM" }, error: world.error, projects: world.projects } };
    if (url === "/api/hub/doctor") return { status: 200, data: world.doctor };
    if (url.endsWith("/api/auto/ready")) return world.ready ? { status: 200, data: world.ready } : { status: 503, data: { error: "看板没有回应" } };
    if (sub && !world.tasks[sub]) return { status: 503, data: { error: "看板没有回应" } };
    if (sub || url === "/api/state") return { status: 200, data: { tasks: world.tasks[sub] || [], agents: [], me: world.me, project_name: "cgm", work_root: "F:\\work" } };
    if (url.endsWith("/api/auto/state")) return { status: 200, data: { enabled: true, tasks: {}, tests: {}, waiting: {}, assignments: {} } };
    return { status: 200, data: url.includes("/api/chat/state") ? { project: "cgm", group: "cgm", groups: [], members: [] } : {} };
  });
  await ui.message("hello");
  const b = ui.boxes, all = (tag, box = b["guide-view"]) => Array.from(box.querySelectorAll(tag));
  Object.assign(ui, { world, store, all, saved: () => JSON.parse(store.getItem(KEY) || "null"), shown: () => { const s = ui.text(b["guide-body"]); assert.doesNotMatch(s, /\[object|undefined/); return s; },
    go: async (to) => { ui.navigate(to); await ui.flush(); ui.navigate(ui.location.hash || "#"); await ui.flush(); },  // 页面自己换过地址时，浏览器会再触发一次 hashchange
    reread: async () => { ui.run("loadHub(); loadDoctor()"); await ui.flush(); },
    button: (label, box) => all("button", box).find((n) => ui.text(n) === label),
    link: (label) => all("a").find((n) => ui.text(n) === label),
    next: () => all("button", b["guide-foot"]).find((n) => ui.text(n) === "下一步"),
    steps: () => all("li", b["guide-steps"]).map((li) => [ui.text(li).includes("已完成"), li["aria-current"] === "step"]),
    current: () => ui.steps().findIndex(([, now]) => now) + 1, done: () => ui.steps().map(([done]) => done) });
  return ui;
}

// ---------- 什么时候显示 ----------

test("一个项目都没有接入时，打开总入口先看到向导", async () => {
  for (const projects of [[], [project("fresh", "unattached")]]) {
    const ui = await open({ projects });
    assert.equal(ui.location.hash, "#guide");
    await ui.go("#guide");
    assert.equal(ui.location.hash, "#guide/1");
    assert.ok(!ui.boxes["guide-view"].hidden && ui.boxes.workbench.hidden);
    assert.equal(ui.current(), 1);
  }
});

test("有项目、跳过了、用专用密钥登录、不是停在首页、项目清单读不了、在子项目里：都不自动显示", async () => {
  const cases = { 运行中的项目: [{ projects: [project("shop")], tasks: { shop: [] } }], 停着的项目: [{ projects: [project("shop", "stopped")] }], 跳过: [{}, { saved: { skipped: true } }],
    专用密钥: [{ me: { name: "Jarvis", grants: ["project"] } }], 别的页面: [{}, { hash: "#tasks" }], 清单读不了: [{ error: "projects.json 读不了" }], 子项目: [{ tasks: { shop: [] } }, { pathname: "/p/shop/" }] };
  for (const [name, args] of Object.entries(cases)) {
    const ui = await open(...args);
    assert.equal(ui.location.hash, args[1]?.hash || "", name);
    assert.ok(ui.boxes["guide-view"].hidden, name);
  }
});

test("只在打开页面时判断一次：回到工作台以后不再跳走", async () => {
  const ui = await open();
  await ui.go("#guide");
  await ui.go("#");
  await ui.message("changed");
  await ui.reread();
  assert.equal(ui.location.hash, "");
});

test("点「跳过」以后不再自动出现；设置的「常规」里能重新打开", async () => {
  const ui = await open();
  await ui.go("#guide");
  ui.boxes["guide-skip"].click();
  assert.ok(["", "#"].includes(ui.location.hash));
  assert.equal(ui.saved().skipped, true);
  const again = await open({}, { saved: ui.saved() });
  assert.equal(again.location.hash, "");
  await again.go("#settings");
  const box = again.run("guideBox");
  assert.match(again.text(box), /首次使用向导/);
  assert.equal(box.parentNode, again.run("generalBox.parentNode"));  // 在「常规」这一节里
  const link = again.all("a", box)[0];
  assert.equal(link.href, "/#guide");
  await again.go("#guide");
  assert.equal(again.location.hash, "#guide/1");
  assert.ok(!again.boxes["guide-view"].hidden);
});

test("浏览器里存的内容坏了时当作没有存过", async () => {
  for (const saved of ["x", { trusted: "x" }, null]) {
    const ui = await open({}, { saved: saved ?? undefined });
    assert.equal(ui.location.hash, "#guide");
  }
});

// ---------- 四步的判断 ----------

test("第 1 步：没检查过、正在检查、没通过都不能继续，直接打开后面的地址也停在第 1 步；通过以后才行", async () => {
  const ui = await open({ projects: [project("shop")], tasks: { shop: [{ id: 1, status: "todo" }] } }, { saved: { trusted: ["F:\\work\\shop"] } });
  for (const state of [NEVER, { running: true, result: null }, doctor({ "Git 命令": ["不通过", "找不到 git " + payload] })]) {
    ui.world.doctor = state;
    await ui.go("#guide/4");
    assert.equal(ui.current(), 1);
    assert.equal(ui.done()[0], false);
    assert.ok(ui.next().disabled);
  }
  assert.ok(ui.shown().includes("找不到 git " + payload));
  assert.deepEqual(ui.all("img"), []);
  assert.doesNotMatch(ui.shown(), /能用的不够两家/);  // 两家都好好的，不提安装
  ui.world.doctor = doctor();
  await ui.reread();
  assert.deepEqual(ui.done(), [true, true, true, true]);
  assert.equal(ui.current(), 4);  // 地址里要的就是第 4 步
});

test("第 1 步：不够两家时写清楚装哪个、怎么登录，命令能复制；登录状态无法确认的不算没登录", async () => {
  const ui = await open({ doctor: doctor({ "Codex CLI": ["不通过", "没有找到"], "Codex CLI 登录": ["不通过", "没有安装"], "Claude Code 登录": ["无法确认", "请自己确认"], 跨厂商评审: ["不通过", "只有一家能用"] }) });
  await ui.go("#guide");
  assert.match(ui.shown(), /能用的不够两家/);
  assert.match(ui.shown(), /安装 Codex CLI，再登录，在 PowerShell 里运行：codex login/);
  assert.doesNotMatch(ui.shown(), /claude auth login/);
  ui.button("复制命令").click();
  assert.deepEqual(ui.copied, ["codex login"]);
  ui.world.doctor = doctor({ "Claude Code 登录": ["不通过", "没有登录"], 跨厂商评审: ["不通过", "只有一家能用"] });
  await ui.reread();
  assert.match(ui.shown(), /登录 Claude Code，在 PowerShell 里运行：claude auth login/);
  assert.doesNotMatch(ui.shown(), /安装 Claude Code/);
});

test("第 1 步：点「开始检查」发一次请求，检查完自动更新", async () => {
  const ui = await open();
  await ui.go("#guide");
  ui.calls.length = 0;
  ui.world.doctor = { running: true, result: null };
  ui.button("开始检查").click();
  await ui.flush();
  assert.deepEqual(ui.calls.filter(([, url]) => url === "/api/hub/doctor").map(([method]) => method), ["POST"]);
  assert.match(ui.shown(), /正在检查/);
  ui.world.doctor = doctor();
  await ui.elapse(1000);
  assert.ok(ui.done()[0] && !ui.next().disabled);
});

test("第 2 步：项目没有运行不算完成，变成「运行中」才行；停着的可以启动", async () => {
  const ui = await open({ doctor: doctor() });
  await ui.go("#guide");
  assert.equal(ui.location.hash, "#guide/2");  // 检查已经通过：直接到第一个没完成的一步
  assert.match(ui.shown(), /还没有项目/);
  for (const status of ["unattached", "starting", "stopped"]) {
    ui.world.projects = [project("shop", status)];
    await ui.reread();
    assert.equal(ui.done()[1], false, status);
    assert.ok(ui.next().disabled, status);
  }
  ui.world.posts["/api/hub/projects/shop/start"] = () => { ui.world.projects = [project("shop")]; ui.world.tasks.shop = []; return { status: 200, data: {} }; };
  ui.button("启动").click();
  await ui.flush();
  assert.equal(ui.done()[1], true);
  ui.next().click();
  await ui.go(ui.location.hash);
  assert.equal(ui.current(), 3);
});

test("第 2 步：同一个表单可以接入已有项目，也可以新建；建好并运行以后能继续", async () => {
  const ui = await open({ projects: [project("old")], tasks: { old: [], blank: [] }, doctor: doctor() });
  await ui.go("#guide/2");
  const form = ui.boxes["guide-add"];
  assert.ok(!form.hidden);
  ui.button("添加项目", form).click();
  const input = ui.all("input", form)[0];
  ui.button("新建项目", form).click();
  input.value = "F:\\work\\blank";
  await ui.reread();
  assert.equal(ui.all("input", form)[0], input);  // 后台刷新不打断输入
  ui.world.posts["/api/hub/create"] = () => {
    ui.world.projects = [project("old"), project("blank", "starting")];
    return { status: 200, data: { name: "blank", path: "F:\\work\\blank", commit: "0123456789abcdef", uncommitted: "", manual: [], plugin: "agy", project: {}, problem: "" } };
  };
  ui.button("新建", form).click();
  await ui.flush();
  assert.match(ui.text(form), /已新建 blank.*点「下一步」/);
  assert.ok(ui.next().disabled);  // 选中的是刚建的这个，它还没有运行
  ui.world.projects = [project("old"), project("blank")];
  await ui.elapse(2000);
  assert.ok(!ui.next().disabled);
  ui.next().click();
  await ui.go(ui.location.hash);
  assert.match(ui.shown(), /F:\\work\\blank/);
  await ui.go("#projects");  // 表单回到项目页
  assert.ok(ui.button("添加项目", ui.boxes["projects-add"]));
  assert.equal(ui.button("添加项目", form), undefined);
});

test("第 3 步：给出两家的命令，路径里的单引号转义；由人点「我已完成」，按项目记，可以取消", async () => {
  const path = "F:\\work\\it's";
  const ui = await open({ projects: [project("its", "running", path)], tasks: { its: [] }, doctor: doctor() });
  await ui.go("#guide/3");
  assert.equal(ui.current(), 3);
  assert.match(ui.shown(), /没有信任的目录，它们不加载里面的配置/);
  for (const button of ui.all("button", ui.boxes["guide-body"]).filter((n) => ui.text(n) === "复制命令")) button.click();
  assert.deepEqual(ui.copied, ["claude", "codex"].map((cli) => `Set-Location -LiteralPath 'F:\\work\\it''s'; ${cli}`));
  assert.ok(ui.next().disabled);
  ui.button("我已完成").click();
  assert.deepEqual(ui.saved().trusted, [path]);
  assert.equal(ui.done()[2], false);  // 还要核对自动流转能不能开工（T-154）
  await ui.flush();
  assert.ok(ui.done()[2] && !ui.next().disabled);
  ui.button("还没做，取消确认").click();
  assert.deepEqual(ui.saved().trusted, []);
  assert.ok(ui.next().disabled);
  ui.button("我已完成").click();
  ui.world.projects = [project("its", "stopped", path)];  // 项目停了：点过也不算
  await ui.reread();
  assert.deepEqual(ui.done(), [true, false, false, false]);
  assert.equal(ui.current(), 2);
});

test("第 3 步：自动流转停着时点了「我已完成」也不算完成，写明原因和办法；处理完重新打开以后才算（T-154）", async () => {
  const why = "检测到受保护路径相对 HEAD 有改动：.claude/x.json。" + payload, on = "/p/shop/api/auto/on";
  const ui = await open({ projects: [project("shop")], tasks: { shop: [] }, doctor: doctor(), ready: { problems: [why], enabled: false } });
  await ui.go("#guide/3");
  const asked = () => ui.calls.filter(([, url]) => url.endsWith("/api/auto/ready")).length;
  assert.equal(asked(), 0);  // 没点「我已完成」时不查
  ui.button("我已完成").click();
  assert.match(ui.shown(), /正在核对自动流转能不能开工/);
  await ui.flush();
  assert.equal(asked(), 1);
  assert.ok(ui.shown().includes("自动流转现在不能开工，这一步还没有完成") && ui.shown().includes(why));
  assert.deepEqual(ui.all("img"), []);
  assert.equal(ui.done()[2], false);
  assert.equal(ui.current(), 3);
  assert.ok(ui.next().disabled);
  assert.match(ui.next().title, /自动流转能开工以后才能继续/);
  await ui.go("#guide/4");  // 直接打开后面的地址也不行
  assert.equal(ui.current(), 3);
  await ui.go("#guide/3");

  ui.world.posts[on] = () => ({ status: 409, data: { error: "另一个看板实例正在负责" } });
  ui.button("重新打开自动流转").click();
  await ui.flush();
  assert.match(ui.shown(), /没有打开.*另一个看板实例正在负责/);
  assert.equal(ui.done()[2], false);
  ui.world.posts[on] = () => { ui.world.ready = { problems: [], enabled: true }; return { status: 200, data: {} }; };
  ui.button("重新打开自动流转").click();
  await ui.flush();
  assert.deepEqual(ui.calls.filter(([method]) => method === "POST").map(([, url]) => url), [on, on]);
  assert.equal(ui.done()[2], true);
  assert.ok(!ui.next().disabled);
  assert.match(ui.shown(), /可以开工/);
  assert.doesNotMatch(ui.shown(), /没有打开/);
});

test("第 3 步：开关开着但有要处理的文件时只给「重新核对」；没有查成也不算完成（T-154）", async () => {
  const ui = await open({ projects: [project("shop")], tasks: { shop: [] }, doctor: doctor(), ready: { problems: ["项目里有还没提交的改动"], enabled: true } }, { saved: { trusted: ["F:\\work\\shop"] } });
  await ui.go("#guide/4");
  assert.equal(ui.current(), 3);
  assert.equal(ui.button("重新打开自动流转"), undefined);
  ui.world.ready = null;
  ui.button("重新核对").click();
  await ui.flush();
  assert.match(ui.shown(), /没有查成自动流转能不能开工：看板没有回应/);
  assert.equal(ui.done()[2], false);
  ui.world.ready = { problems: [], enabled: true };
  ui.button("重新核对").click();
  await ui.flush();
  assert.equal(ui.done()[2], true);
});

test("第 4 步：写明会用掉额度；项目里真的有任务才算完成，读不到时不算", async () => {
  const ui = await open({ projects: [project("shop")], tasks: { shop: [] }, doctor: doctor() }, { saved: { trusted: ["F:\\work\\shop"] } });
  await ui.go("#guide");
  assert.equal(ui.location.hash, "#guide/4");
  assert.match(ui.shown(), /用会员登录的会用掉会员额度，用 API 接入的按 API 计费/);
  assert.equal(ui.link("打开填好的任务").href, "/p/shop/#first-task");
  assert.equal(ui.done()[3], false);
  assert.equal(ui.link("完成，回到工作台"), undefined);
  ui.world.tasks = {};
  await ui.reread();
  assert.match(ui.shown(), /读不到 shop 的任务：看板没有回应/);
  assert.equal(ui.done()[3], false);
  ui.world.tasks = { shop: [{ id: 1, status: "todo" }] };
  await ui.reread();
  assert.equal(ui.done()[3], true);
  assert.equal(ui.link("完成，回到工作台").href, "#");
  assert.equal(ui.link("查看任务").href, "/p/shop/#tasks");
});

// ---------- 填好的任务 ----------

test("#first-task：打开新建任务表单并填好，两家不同，不勾自动开工；不创建，也不改保存的选择", async () => {
  const store = storage("dark"), choice = JSON.stringify({ implementer: "codex", reviewer: "claude", auto_start: true }), key = "nexus:v5:create:shop";
  store.setItem(key, choice);
  const ui = page("#first-task", store, false, undefined, "/p/shop/"), b = ui.boxes;
  await ui.boot(async (url) => ({ status: 200, data: url.endsWith("/api/state") ? { tasks: [], agents: [], me: null, project_name: "shop" }
    : url.endsWith("/api/auto/state") ? { enabled: true, tasks: {}, tests: {}, waiting: {}, assignments: {} }
    : url.includes("/api/chat/state") ? { project: "shop", group: "shop", groups: [], members: [] } : {} }));
  assert.equal(ui.location.hash, "#tasks");
  ui.navigate("#tasks");
  await ui.message("hello");
  assert.ok(!b.newtask.hidden && !b["nt-first"].hidden && !b["task-view"].hidden);
  assert.match(b["nt-title"].value, /README/);
  assert.match(b["nt-spec"].value, /## 验收标准/);
  assert.deepEqual([b["nt-impl"].value, b["nt-reviewer"].value, b["nt-auto"].checked], ["claude", "codex", false]);
  assert.equal(store.getItem(key), choice);
  assert.deepEqual(ui.calls.filter(([method]) => method !== "GET"), []);
  b["nt-title"].value = "改过的标题";
  ui.navigate("#git");
  ui.navigate("#tasks");
  assert.equal(b["nt-title"].value, "改过的标题");  // 只填一次
});

test("这个项目还没有配置自动流转时，示例也不会在配置好以后变成自动开工", async () => {
  const ui = page("", storage("dark"), true, undefined, "/p/shop/"), b = ui.boxes;
  b["nt-auto"].checked = true;
  ui.run("autoWish = true; firstWanted = true; openFirstTask()");
  assert.equal(b["nt-auto"].checked, false);
  assert.equal(ui.run("autoWish"), false);
});
