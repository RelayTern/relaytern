// node --test tests/test_v5_asks.js
// T-136「等你确认」：待你处理里的事项、「去处理」只打开确认框或页面、「忽略」、其他项目的入口、桌面通知；用密钥登录时完成任务和填写验收说明。
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { page } = require("./v5_dom");

const BAD = "<img src=x onerror=alert(1)>";
const auto = { enabled: true, owner: true, halt: "", tasks: {}, tests: {}, dirs: {}, running: null, interrupted: null, runs: 0, daily_runs: 9, max_rounds: 3 };
const git = { branch: "dev", remote: "origin", upstream: "dev", ahead: 2, behind: 0 };
const ask = (id, action, name, task = null, missing = "只有本人能做") => ({ id, via: "Jarvis", action, name, task, missing, at: "2026-12-29T01:00:00+00:00" });
const PUSH = ask(1, "push", "推送", null, "没有「推送」授权"), COMMIT = ask(2, "commit", "提交并完成", "T-007", "没有全量测试通过的结果");
const task = (more) => ({ key: "T-007", id: 7, title: "测试", spec: "规格", status: "approve", owner: null, implementers: "claude", ...more });
const state = (asks, more) => ({ me: null, project_name: "demo", agents: [], in_flight: task(more), tasks: [task(more)], asks });
const passed = { state: "pass", command: ["pytest"], at: "2026-12-28T00:00:00+00:00" };
const preview = (more) => ({ files: [{ path: "a.py", status: "修改" }], problems: [], message: "feat: 测试 (T-007)", tests: null, task_md: false, ...more });
const pushPreview = { branch: "dev", remote: "origin", upstream: "dev", visibility: "private", visibility_reason: "", ahead: 2, commits: [], files: [], problems: [], target: "t" };

function open(asks, hash = "", more = {}) {
  const ui = page(hash, undefined, false);
  ui.renderState(state(asks, more), auto, git);
  for (const card of ui.boxes["settings-sections"].children) card.scrollIntoView = () => {};
  const rows = () => Array.from(ui.boxes.attention.children).slice(1).filter((r) => typeof r !== "string" && /请求「/.test(ui.text(r)));
  return { ...ui, rows, go: (i) => rows()[i].children[1].click(), ignore: (i) => rows()[i].children[2] };
}
const posts = (ui) => ui.calls.filter((c) => c[0] !== "GET");

test("待你处理列出谁、想做什么、哪个任务、什么时间、缺什么；名字按文本显示", () => {
  const ui = open([PUSH, COMMIT, { ...ask(3, "keys", "管理专用密钥"), via: BAD }]), texts = ui.rows().map((r) => ui.text(r));
  assert.equal(texts.length, 3);
  assert.match(texts[0], /^demo · Jarvis 请求「推送」 · .*\d\d:\d\d · 没有「推送」授权去处理忽略$/);
  assert.match(texts[1], /^demo · T-007 · Jarvis 请求「提交并完成」 · .* · 没有全量测试通过的结果去处理忽略$/);
  assert.ok(texts[2].includes(`${BAD} 请求「管理专用密钥」`));
  assert.match(ui.text(ui.boxes.attention), /^4待你处理/);  // 加上待人工确认的那一条
  ui.renderState(state([]), auto, git);
  assert.equal(ui.rows().length, 0);  // 后台说没有了，就消失
});

test("去处理·推送：打开推送确认框，不勾选、不确认就什么都不发", async () => {
  const ui = open([PUSH]);
  ui.reply(pushPreview);
  await ui.go(0);
  await ui.flush();
  assert.equal(ui.topDialog(), "push-dialog");
  assert.deepEqual([ui.boxes["push-confirm"].checked, ui.boxes["push-ok"].disabled], [false, true]);
  assert.deepEqual(ui.calls.map((c) => c.slice(0, 2)), [["GET", "/api/push/preview"]]);
});

test("去处理·推送：已经没有要推送的，写明原因，不打开也不发请求", async () => {
  const ui = open([PUSH]);
  ui.renderState(state([PUSH]), auto, { ...git, ahead: 0, problem: "没有要推送的提交" });
  await ui.go(0);
  assert.equal(ui.topDialog(), undefined);
  assert.match(ui.text(ui.boxes.toast), /没有要推送的提交/);
  assert.deepEqual(ui.calls, []);
});

test("去处理·提交并完成和同步：到这个任务，打开确认框，照常要本人勾选", async () => {
  for (const item of [COMMIT, ask(4, "sync", "同步目标分支", "T-007")]) {
    const ui = open([item]);
    ui.go(0);
    assert.equal(ui.location.hash, "#tasks/T-007");
    ui.reply(preview());
    ui.navigate("#tasks/T-007");
    await ui.flush();
    assert.equal(ui.topDialog(), "commit-dialog");
    assert.ok(ui.boxes["commit-ok"].disabled && !ui.boxes["commit-tests-row"].hidden && ui.boxes["commit-accept"].hidden);
    assert.deepEqual(posts(ui), []);
    ui.reply({ commit: "a".repeat(40) });
    ui.boxes["commit-tests"].check();
    await ui.boxes["commit-ok"].click();
    assert.deepEqual(posts(ui), [["POST", "/api/tasks/7/commit", { message: "feat: 测试 (T-007)", tests_confirmed: true }]]);  // 和本人平时点的完全一样
  }
});

test("去处理·其他：只到对应的页面，从不发请求；「完成」没有确认框，所以只打开任务", async () => {
  const cases = [["done", "T-007", "#tasks/T-007"], ["clean", "T-007", "#tasks/T-007"], ["limits", null, "#settings"], ["parallel", null, "#settings"], ["records", null, "#settings"],
    ["restart", null, "#settings"], ["stop", null, "#settings"], ["keys", null, "#settings"], ["logout", null, "#settings"], ["project", null, ""], ["sessions", null, ""]];
  for (const [action, key, hash] of cases) {
    const ui = open([ask(5, action, "某件事", key)]);
    await ui.go(0);
    assert.equal(ui.location.hash, hash, action);
    if (hash) ui.navigate(hash);
    await ui.flush();
    assert.equal(ui.topDialog(), undefined, action);
    assert.deepEqual(posts(ui), [], action);
  }
  const ui = open([ask(6, "keys", "管理专用密钥")]);
  ui.go(0);
  ui.run('Object.keys(settingNav).forEach((k) => { settingNav[k].onclick = () => { shown.push(k); }; }); var shown = []');
  ui.navigate("#settings");
  assert.deepEqual(Array.from(ui.run("shown")), ["专用密钥"]);
  assert.ok(ui.run("Object.values(ASK_SETTINGS).every((title) => settingNav[title])"));
});

test("任务状态已经变了：说明原因，不打开确认框", async () => {
  const ui = open([COMMIT], "#ask/commit/T-007", { status: "todo" });
  ui.navigate("#ask/commit/T-007");
  assert.equal(ui.location.hash, "#tasks/T-007");
  ui.navigate("#tasks/T-007");
  await ui.flush();
  assert.equal(ui.topDialog(), undefined);
  assert.match(ui.text(ui.boxes.toast), /T-007 已经不是待人工确认/);
});

test("从其他项目带着 #ask/… 打开：读到数据以后才打开确认框，不直接执行；写错的地址不管", async () => {
  const serve = (url) => {
    if (url.endsWith("/api/state")) return { status: 200, data: state([PUSH]) };
    if (url.endsWith("/api/auto/state")) return { status: 200, data: auto };
    if (url.endsWith("/api/push/status")) return { status: 200, data: git };
    if (url.endsWith("/api/push/preview")) return { status: 200, data: pushPreview };
    if (url.endsWith("/commit-preview")) return { status: 200, data: preview() };
    if (url.includes("/api/chat/state")) return { status: 200, data: { group: "main", groups: [], members: [] } };
    return { status: url.includes("/api/hub/") ? 404 : 200, data: {} };
  };
  for (const [hash, to, dialog] of [["#ask/push", "#", "push-dialog"], ["#ask/commit/T-007", "#tasks/T-007", "commit-dialog"], ["#ask/keys", "#settings", undefined], ["#ask/<b>", "#ask/<b>", undefined]]) {
    const ui = page(hash, undefined, false, undefined, "/p/demo/");
    await ui.boot(serve);
    assert.equal(ui.location.hash, to, hash);
    assert.equal(ui.topDialog(), undefined, hash);  // 数据还没读到
    await ui.message("hello");
    await ui.flush();
    assert.equal(ui.topDialog(), dialog, hash);
    assert.deepEqual(posts(ui), [], hash);
  }
});

test("其他项目的事项：「去处理」打开它自己的页面，「忽略」发给它", async () => {
  const ui = page("", undefined, false);
  ui.renderState({ ...state([]), in_flight: null, tasks: [] }, auto, git);
  ui.reply({ ...state([COMMIT, PUSH]), project_name: "shop" });
  ui.reply(auto);
  await ui.run('H = { hub: { name: "cgm" }, projects: [{ name: "shop", status: "running" }] }; loadAttention()');
  const rows = Array.from(ui.boxes.attention.children).slice(1).filter((r) => /请求「/.test(ui.text(r)));
  assert.deepEqual(rows.map((r) => [r.children[1].href, !r.children[1].onclick]), [["/p/shop/#ask/commit/T-007", true], ["/p/shop/#ask/push", true]]);
  ui.reply({ asks: [PUSH] });
  ui.reply({ ...state([PUSH]), project_name: "shop" });
  ui.reply(auto);
  await rows[0].children[2].click();
  assert.deepEqual(posts(ui), [["POST", "/p/shop/api/asks/2/dismiss", {}]]);
  assert.doesNotMatch(ui.text(ui.boxes.attention), /提交并完成/);
});

test("忽略：只发忽略这一条，然后重新读取；没做成时提示；用密钥登录的不能点", async () => {
  const ui = open([PUSH, COMMIT]);
  ui.reply({ asks: [COMMIT] });
  await ui.ignore(0).click();
  assert.deepEqual([posts(ui), ui.refreshes()], [[["POST", "/api/asks/1/dismiss", {}]], 1]);
  ui.reply({ error: "任务库写不了" }, 400);
  await ui.ignore(0).click();
  assert.match(ui.text(ui.boxes.toast), /没有忽略成：任务库写不了/);
  ui.renderState({ ...state([PUSH]), me: { name: "Jarvis", grants: ["push"] } }, auto, git);
  assert.ok(ui.ignore(0).disabled);
  assert.equal(ui.text(ui.ignore(0)), "忽略 · 只有本人能做");
});

test("桌面通知的事项：每条一次，编号不变就不重复；点开到「去处理」的地方", () => {
  const ui = page("", undefined, false);
  const items = (asks) => JSON.parse(ui.run(`JSON.stringify([...noticeItems(${JSON.stringify({ tasks: [], asks })}, ${JSON.stringify(auto)})])`));
  assert.deepEqual(items([PUSH, COMMIT]), [["ask:1", { key: "", say: "Jarvis 请求「推送」，等你确认", to: "#ask/push" }],
    ["ask:2", { key: "T-007", say: "Jarvis 请求「提交并完成」，等你确认", to: "#ask/commit/T-007" }]]);
  assert.deepEqual(items(undefined), []);  // 还没重启的旧看板没有这一项
  ui.run('openNotice("", "T-007", "#ask/commit/T-007")');
  assert.equal(ui.location.hash, "#ask/commit/T-007");
});

// ---------- 用密钥登录时完成任务 ----------

const me = (...grants) => ({ name: "Jarvis", grants });
const find = (ui, label) => ui.buttons().find((x) => ui.text(x) === label);

test("用密钥登录：条件都满足才能点「提交并完成」，提交说明不能改，没有可勾选的", async () => {
  const ui = page(), b = ui.boxes;
  ui.renderState({ ...state([]), me: me() }, auto, git);
  for (const [more, why] of [[{}, /没有全量测试通过的结果/], [{ tests: passed, problems: ["暂存区已经有内容"] }, /暂存区已经有内容/],
    [{ tests: passed, committed: false, confirm_tests: false, merge: { target: "main", problems: ["主目录有未提交的改动"] } }, null], [{ tests: passed }, ""]]) {
    ui.reply(preview(more));
    await find(ui, "提交并完成").click();
    assert.equal(b["commit-ok"].disabled, why !== "", String(why));
    if (why) assert.match(ui.text(b["commit-problems"]), why);
    if (why === null) assert.match(ui.text(b["commit-blockers"]), /^现在还不能合并.*\n· 主目录有未提交的改动$/);
    assert.ok(b["commit-tests-row"].hidden && b["commit-msg"].readOnly && b["commit-accept"].hidden);
    if (why !== "") b["commit-cancel"].click();
  }
  ui.reply({ error: "T-007 现在不能由「Jarvis」提交并完成，什么都没做。还缺：\n· 要先同步目标分支", missing: ["要先同步目标分支"] }, 403);
  await b["commit-ok"].click();
  assert.match(ui.text(b["commit-error"]), /还缺：\n· 要先同步目标分支/);
  assert.deepEqual(posts(ui), [["POST", "/api/tasks/7/commit", { message: "feat: 测试 (T-007)", tests_confirmed: false }]]);
});

test("提交确认框（T-139）：条件不满足时有「请本人处理」，点了只留一条、不提交；条件满足、或者本人登录时没有", async () => {
  const sync = { result: "choose", count: 1, rules: ["SPEC.md"], both: [], choices: { review: "r", unrelated: "u" }, problem: "" }, merge = { target: "main", problems: [] };
  const behind = { count: 1, rules: [], problem: "", held: false, can: false }, dirs = { ...auto, dirs: { "T-007": { path: "D:\\w", branch: "task/T-007", main: [] } } };
  const cases = [["提交并完成", "commit", {}, {}], ["提交并完成", "commit", {}, { tests: passed, merge: { ...merge, problems: ["主目录有未提交的改动"] } }],
    ["提交并同步", "sync", { behind }, { tests: passed, committed: false, merge, sync }], ["完成", "done", { spec: "人工验收：看一眼" }, { tests: passed }]];
  for (const [label, action, more, answer] of cases) {
    const ui = page(), b = ui.boxes, draw = (who, asks = []) => ui.renderState({ ...state(asks, more), me: who, flow: { target: "main" } }, dirs, git);
    draw(me());
    ui.reply(preview(answer));
    await find(ui, label).click();
    assert.deepEqual([b["commit-request"].hidden, b["commit-request"].disabled, ui.text(b["commit-request"]), b["commit-ok"].disabled], [false, false, "请本人处理", true], action);
    ui.reply({ error: "T-007 现在没有要做的" }, 400);
    await b["commit-request"].click();
    assert.match(ui.text(b["commit-error"]), /没有留下「等你确认」：T-007 现在没有要做的/);
    const kept = { ...ask(9, action, label, "T-007"), via: "Jarvis" };
    ui.reply({ asks: [kept] });
    await b["commit-request"].click();
    assert.deepEqual(posts(ui), Array(2).fill(["POST", "/api/asks", { action, task: "T-007" }]), action);
    assert.deepEqual([b["commit-request"].disabled, ui.text(b["commit-request"]), ui.text(b["commit-error"]), ui.topDialog()], [true, "已请本人处理", "", "commit-dialog"]);
    b["commit-cancel"].click();
  }
  for (const [who, answer] of [[null, {}], [null, { tests: passed, problems: ["暂存区已经有内容"] }], [me(), { tests: passed }]]) {
    const ui = page(), b = ui.boxes;
    ui.renderState({ ...state([]), me: who }, auto, git);
    ui.reply(preview(answer));
    await find(ui, "提交并完成").click();
    assert.ok(ui.topDialog() === "commit-dialog" && b["commit-request"].hidden, JSON.stringify([who, answer]));
  }
});

test("提交确认框打开以后条件变了：后台拒绝时已经留了一条，按钮跟着出现", async () => {
  const ui = page(), b = ui.boxes;
  ui.renderState({ ...state([]), me: me() }, auto, git);
  ui.reply(preview({ tests: passed }));
  await find(ui, "提交并完成").click();
  ui.reply({ error: "还缺：要先同步目标分支", missing: ["要先同步目标分支"] }, 403);
  await b["commit-ok"].click();
  assert.ok(!b["commit-request"].hidden);
  ui.renderState({ ...state([COMMIT]), me: me() }, auto, git);
  assert.deepEqual([b["commit-request"].disabled, ui.text(b["commit-request"])], [true, "已请本人处理"]);
});

test("用密钥登录、规格里有「人工验收」：没有授权不能点；有授权要填 10 个字以上的验收说明；「完成」也一样", async () => {
  const spec = "人工验收：看一眼页面";
  for (const [label, path] of [["提交并完成", "commit"], ["完成", "done"]]) {
    const ui = page(), b = ui.boxes, draw = (who) => ui.renderState({ ...state([], { spec }), me: who }, auto, git);
    draw(me());
    ui.reply(preview({ tests: passed }));
    await find(ui, label).click();
    b["commit-accept"].value = "看过页面，推送和忽略都正常";
    b["commit-accept"].oninput();
    assert.ok(b["commit-ok"].disabled);
    assert.match(ui.text(b["commit-problems"]), /没有授权代做，要由本人验收/);
    b["commit-cancel"].click();
    draw(me("accept"));
    ui.reply(preview({ tests: passed }));
    await find(ui, label).click();
    assert.deepEqual([b["commit-accept"].hidden, b["commit-accept"].value, b["commit-ok"].disabled], [false, "", true]);
    for (const [text, ok] of [["看过了，都正常", false], ["  看过了，都正常     ", false], ["看过页面，推送和忽略都正常", true]]) {
      b["commit-accept"].value = text;
      b["commit-accept"].oninput();
      assert.equal(!b["commit-ok"].disabled, ok, text);
    }
    ui.reply({ commit: "a".repeat(40) });
    await b["commit-ok"].click();
    const [[, url, body]] = posts(ui);
    assert.deepEqual([url, body.acceptance, !!body.tests_confirmed], [`/api/tasks/7/${path}`, "看过页面，推送和忽略都正常", false]);
  }
});

test("本人完成有「人工验收」的任务：不问验收说明，请求和以前一样", async () => {
  const ui = page(), b = ui.boxes;
  ui.renderState(state([], { spec: "人工验收：看一眼" }), auto, git);
  ui.reply({});
  await find(ui, "完成").click();
  assert.deepEqual(ui.calls, [["POST", "/api/tasks/7/done", { reason: null }]]);
  ui.reply(preview({ tests: passed }));
  await find(ui, "提交并完成").click();
  assert.ok(b["commit-accept"].hidden && !b["commit-msg"].readOnly && !b["commit-ok"].disabled);
});

test("历史里看得到全文的验收说明和代做的人", () => {
  const note = "检查了三处：\n1. 推送确认框\n2. 忽略\n3. " + "长".repeat(300);
  const ui = page(), event = (id, actor, action, from, to, more) => ({ id, actor, action, from_status: from, to_status: to, created_at: `2026-12-28T00:0${id}:00+00:00`, via: null, detail: null, ...more });
  const events = [event(1, "human", "create", null, "todo"), event(2, "codex", "claim", "todo", "doing"), event(3, "codex", "submit", "doing", "review"), event(4, "claude", "claim", "review", "reviewing"),
    event(5, "claude", "review_pass", "reviewing", "approve"), event(6, "human", "accept", "approve", "approve", { via: "Jarvis", detail: note }), event(7, "human", "done", "approve", "done", { via: "Jarvis", detail: "已核对" })];
  const down = ui.run(`(() => { const e = ${JSON.stringify(events)}; return el("div", null, relayDown(trailSteps(e, { key: "T-1", status: "done" }), eventSays(e, []), [])); })()`);
  assert.ok(ui.text(down).includes(`Jarvis（代你操作）做了人工验收：${note}`), ui.text(down));
  assert.equal(ui.text(down).split("推送确认框").length, 2);  // 只写一遍
  const steps = ui.run(`trailSteps(${JSON.stringify(events)}, { key: "T-1", status: "done" }).map(stepName)`);
  assert.equal(steps.at(-1), "Jarvis（代你操作）提交并完成");
  const security = ui.run(`el("div", null, securityEvents({ problems: [], events: [{ time: "2026-12-28T00:00:00+00:00", type: "accept", detail: "看过了", via: "Jarvis" }] }))`);
  assert.ok(ui.text(security).includes("代做验收Jarvis（代你操作） · 看过了"));
});
