// node --test tests/test_v5_keys.js
// T-135 专用密钥：设置页的生成、授权和作废；用密钥登录时顶栏的名字和各个按钮；历史和安全事件里的「代你操作」。
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { page } = require("./v5_dom");

const GRANTS = { push: "推送", limits: "改额度和限流", accept: "代做人工验收" };
const BAD = "<img src=x onerror=alert(1)>";
const auto = { enabled: false, owner: true, daily_runs: 9, runs: 0, max_rounds: 3, tasks: {}, dir: "D:\\d\\runs", global: { agents: {}, limit: 9, runs: 0, parallel: { on: false } } };
const git = { branch: "dev", remote: "origin", upstream: "dev", ahead: 2, behind: 0 };
const me = (...grants) => ({ name: "Jarvis", grants });

function settings(who = null, keys = { grants: GRANTS, keys: [] }) {
  const ui = page("#settings"), box = ui.boxes["settings-sections"];
  const draw = (user = who) => ui.renderState({ me: user, project_name: "demo", tasks: [], agents: [{ name: "codex" }] }, auto, git);
  ui.run(`KEYS = ${JSON.stringify(keys)}`);
  draw();
  const button = (label) => ui.buttons(box).find((b) => ui.text(b) === label || b["aria-label"] === label);
  return { ...ui, box, button, draw, set: (value) => { ui.run(`KEYS = ${JSON.stringify(value)}`); draw(); } };
}

test("生成：原文只显示一次，能复制；点「我已保存」、离开设置页后页面里就没有了", async () => {
  for (const leave of [(ui) => ui.button("我已保存").click(), (ui) => ui.navigate("#tasks")]) {
    const ui = settings();
    ui.run('keyName.value = "Jarvis"');
    ui.reply({ id: 1, name: "Jarvis", key: "nxk_secret" });
    await ui.button("生成").click();
    assert.deepEqual(ui.calls, [["POST", "/api/auth/keys", { name: "Jarvis" }]]);
    assert.equal(ui.run("keyName.value"), "");
    assert.match(ui.text(ui.box), /「Jarvis」的密钥，只显示这一次nxk_secret/);
    ui.draw();  // 后台刷新不影响
    await ui.button("复制密钥").click();
    assert.deepEqual(ui.copied, ["nxk_secret"]);
    leave(ui);
    assert.doesNotMatch(ui.text(ui.box), /nxk_secret/);
  }
});

test("生成失败写明原因，名字留着", async () => {
  const ui = settings();
  ui.run('keyName.value = "Jarvis"');
  ui.reply({ error: "「Jarvis」已经用过" }, 400);
  await ui.button("生成").click();
  assert.match(ui.text(ui.box), /没有做成：「Jarvis」已经用过/);
  assert.equal(ui.run("keyName.value"), "Jarvis");
});

test("授权默认全关，逐项打开和关闭；作废要先确认；名字按文本显示", async () => {
  const key = (grants) => ({ grants: GRANTS, keys: [{ id: 3, name: BAD, grants, created: "2026-12-28T00:00:00+00:00" }] });
  const ui = settings(null, key([])), sw = (label) => ui.button(`允许「${BAD}」${label}`);
  for (const label of Object.values(GRANTS)) assert.equal(sw(label)["aria-checked"], "false");
  assert.match(ui.text(ui.box), /代做人工验收规格里写了「人工验收」的任务，它填写验收说明后也能完成/);
  ui.reply(key(["push"]));
  await sw("推送").click();
  assert.deepEqual(ui.calls.at(-1), ["POST", "/api/auth/keys/3/grant", { grant: "push", on: true }]);
  assert.deepEqual([sw("推送")["aria-checked"], sw("改额度和限流")["aria-checked"]], ["true", "false"]);
  ui.reply(key([]));
  await sw("推送").click();
  assert.deepEqual(ui.calls.at(-1), ["POST", "/api/auth/keys/3/grant", { grant: "push", on: false }]);
  ui.button("作废").click();
  assert.deepEqual([ui.topDialog(), ui.text(ui.boxes["keydel-name"]), ui.focused().id, ui.calls.length], ["keydel-dialog", BAD, "keydel-cancel", 2]);
  ui.reply({ grants: GRANTS, keys: [] });
  await ui.boxes["keydel-ok"].click();
  assert.deepEqual(ui.calls.at(-1), ["POST", "/api/auth/keys/3/revoke", {}]);
  assert.ok(!ui.boxes["keydel-dialog"].open);
});

test("顶栏一直显示密钥的名字；本人登录时没有，按钮照常", () => {
  const ui = page(), pill = ui.boxes.me;
  ui.show();
  assert.ok(pill.hidden && !ui.boxes["push-btn"].disabled);
  const state = (who) => ({ me: who, project_name: "demo", in_flight: null, tasks: [] });
  ui.renderState(state(me()), auto, git);
  assert.deepEqual([pill.hidden, ui.text(pill)], [false, "Jarvis（代你操作）"]);
  for (const hash of ["#tasks", "#git", "#settings", "#"]) { ui.navigate(hash); assert.ok(!pill.hidden, hash); }
  ui.renderState(null, auto, git);  // 一次没读到：沿用上次的
  assert.ok(!pill.hidden);
  ui.renderState(state(null), auto, git);
  assert.ok(pill.hidden);
});

test("推送按钮：没有授权时是「请本人处理」，授权后能点；仓库不是私有的仍然要本人来推", async () => {
  const ui = page(), push = ui.boxes["push-btn"], b = ui.boxes;
  const draw = (who, p = git) => ui.renderState({ me: who, project_name: "demo", in_flight: null, tasks: [] }, auto, p);
  draw(me());
  assert.deepEqual([push.disabled, ui.text(push), ui.text(b["git-push"])], [false, "推送 2 · 请本人处理", "推送 2 · 请本人处理"]);
  for (const p of [{ ...git, ahead: 0 }, { ...git, behind: 1 }, null]) {  // 本人也推不了的，不用请
    draw(me(), p);
    assert.ok(push.disabled && ui.text(push).endsWith(" · 需要本人授权"));
  }
  draw(me("push"));
  assert.deepEqual([push.disabled, ui.text(push)], [false, "推送 2"]);
  const answer = (visibility) => ({ branch: "dev", remote: "origin", upstream: "dev", visibility, visibility_reason: "", ahead: 2, commits: [], files: [], problems: [], target: "t" });
  for (const visibility of ["public", "unknown"]) {
    ui.reply(answer(visibility));
    await push.click();
    assert.ok(b["push-public-row"].hidden, visibility);
    b["push-confirm"].checked = b["push-public"].checked = true;
    b["push-confirm"].onchange();
    assert.ok(b["push-ok"].disabled, visibility);
    assert.match(ui.text(b["push-problems"]), /要由本人来推/);
    b["push-cancel"].click();
  }
  ui.reply(answer("private"));
  await push.click();
  b["push-confirm"].check();
  assert.ok(!b["push-ok"].disabled);
});

const KEYS = { grants: GRANTS, keys: [{ id: 1, name: "Jarvis", grants: ["push"], created: "" }] };

test("设置页：没有授权的写「请本人处理」；授权后和本人的一样；密钥管理和退出所有登录只有本人能做", () => {
  const ui = settings(me(), KEYS);
  const parallel = () => ui.button("允许同一个 AI 同时做两个项目"), limits = () => ui.button("标记限流 Codex");
  assert.deepEqual([parallel().disabled, limits()], [true, undefined]);  // 开关只显示现在开没开，旁边另有按钮
  for (const label of ["标记限流 Codex：请本人处理", "改并行开关 · 请本人处理", "退出所有登录 · 请本人处理", "作废 · 请本人处理", "生成、授权或作废 · 请本人处理"]) assert.ok(!ui.button(label).disabled, label);
  assert.ok(ui.button("允许「Jarvis」改额度和限流").disabled);
  assert.ok(ui.run("keyMake.hidden"));
  ui.draw(me("parallel", "limits"));
  assert.deepEqual([!!parallel().disabled, !!limits().disabled, ui.text(limits()), ui.button("改并行开关 · 请本人处理")], [false, false, "标记限流", undefined]);
  assert.ok(ui.button("退出所有登录 · 请本人处理"));
  ui.draw(null);
  assert.ok(!ui.button("退出所有登录").disabled && !ui.button("作废").disabled && !ui.run("keyMake.hidden"));
  assert.doesNotMatch(ui.text(ui.box), /请本人处理/);
});

// ---------- 「请本人处理」（T-139） ----------

// 每个会换成「请本人处理」的按钮：[动作名, 要的授权, 任务, 按钮在哪, 本人看到的字]
const SPOTS = [
  ["push", "push", null, "right", "推送 2"], ["push", "push", null, "git", "推送 2"], ["records", "records", null, "tasks", "清理日志"], ["clean", null, "T-007", "tasks", "重试清理"],
  ["sessions", "sessions", null, "left", "×"], ["limits", "limits", null, "settings", "标记限流"], ["parallel", "parallel", null, "settings", "改并行开关"],
  ["restart", "board", null, "settings", "重启看板"], ["stop", "board", null, "settings", "关闭看板"], ["keys", null, null, "settings", "作废"], ["logout", null, null, "settings", "退出所有登录"],
];
const ask = (action, task = null, via = "Jarvis") => ({ id: 1, via, action, name: "某件事", task, missing: "没有授权", at: "2026-12-29T01:00:00+00:00" });

function board(where = "settings") {  // 所有这些按钮都在的一个看板；任务页和设置页只在打开时才画
  const ui = page(where === "tasks" ? "#tasks" : "#settings"), b = ui.boxes, done = { key: "T-007", id: 7, title: "测试", status: "done", merge: { step: "clean", text: "" } };
  ui.run(`KEYS = ${JSON.stringify(KEYS)}; H = { hub: { name: "demo", path: "D:/nexus" }, projects: [], launched: true };
    C = { main: "main", group: "main", project: "demo", members: [], groups: [{ id: "main", name: "main", kind: "project" }, { id: "s1", name: "讨论", kind: "project" }] }`);
  const draw = (who, asks = []) => {
    ui.renderState({ me: who, project_name: "demo", in_flight: null, tasks: [done], agents: [{ name: "codex" }], asks }, { ...auto, tasks: { "T-007": { done: true, logs: [] } } }, git);
  };
  const places = { right: () => [b["push-btn"]], git: () => [b["git-push"]], tasks: () => ui.buttons(b["task-groups"]), left: () => ui.buttons(b.sessions), settings: () => ui.buttons(b["settings-sections"]) };
  const find = (where, label) => {  // 左栏的「×」整个换成「请本人处理」，其他的写在后面
    const names = label === "×" ? ["×", "请本人处理", "已请本人处理"] : [label, `${label} · 请本人处理`, `${label} · 已请本人处理`];
    return places[where]().find((x) => names.includes(ui.text(x)));
  };
  return { ...ui, draw, find };
}

test("每个没有授权的按钮：点了只发一次 POST /api/asks，不调用原来的接口、不打开确认框；留过的写「已请本人处理」，不能再点", async () => {
  for (const [action, , key, where, label] of SPOTS) {
    const ui = board(where), name = `${where} ${label}`;
    ui.draw(me());
    const button = ui.find(where, label);
    assert.ok(button && !button.disabled, name);
    assert.match(ui.text(button), /(^| · )请本人处理$/, name);
    assert.match(button.title, /只在看板上留一条「等你确认」，不会执行/, name);
    ui.reply({ asks: [ask(action, key)] });
    await button.click();
    assert.deepEqual(ui.calls, [["POST", "/api/asks", { action, task: key }]], name);
    assert.equal(ui.topDialog(), undefined, name);
    assert.match(ui.text(ui.boxes.toast), /没有执行操作/);
    const after = ui.find(where, label);
    assert.match(ui.text(after), /(^| · )已请本人处理$/, name);
    assert.ok(after.disabled, name);
    ui.draw(me());  // 本人处理或忽略以后，又可以请
    assert.ok(!ui.find(where, label).disabled, name);
  }
});

test("别的密钥、别的任务、别的动作留的不算「已请本人处理」", () => {
  const ui = board("tasks");
  ui.draw(me(), [ask("push", null, "另一个"), ask("clean", "T-008"), ask("records")]);
  assert.equal(ui.text(ui.find("right", "推送 2")), "推送 2 · 请本人处理");
  assert.equal(ui.text(ui.find("tasks", "重试清理")), "重试清理 · 请本人处理");
  assert.equal(ui.text(ui.find("tasks", "清理日志")), "清理日志 · 已请本人处理");
});

test("本人和有授权的密钥：按钮和以前一样，没有「请本人处理」，点了也不发 /api/asks", async () => {
  for (const [action, grant, , where, label] of SPOTS) {
    for (const who of [null, ...(grant ? [me(grant)] : [])]) {
      const ui = board(where), name = `${where} ${label} ${JSON.stringify(who)}`;
      ui.draw(who, [ask(action)]);  // 留过的也不影响
      const button = ui.find(where, label);
      if (action === "parallel") { assert.equal(button, undefined, name); continue; }  // 本人用开关
      assert.equal(ui.text(button), label, name);
      assert.ok(!button.disabled, name);
      ui.reply({ files: [], commits: [], problems: [] });
      ui.reply({ projects: [], hub: {} });
      ui.reply({});
      await button.click();
      assert.ok(!ui.calls.some(([, url]) => url === "/api/asks"), name);
    }
  }
});

test("没有留成：写明原因，按钮还能再点；连点两次只发一次", async () => {
  const ui = board();
  ui.draw(me());
  ui.reply({ error: "任务库写不了" }, 400);
  await ui.find("right", "推送 2").click();
  assert.match(ui.text(ui.boxes.toast), /没有留下「等你确认」：任务库写不了/);
  assert.ok(!ui.find("right", "推送 2").disabled);
  const answer = ui.hold(), push = ui.find("right", "推送 2"), before = ui.calls.length;
  push.click();
  push.click();
  await answer({ asks: [ask("push")] });
  assert.equal(ui.calls.length, before + 1);
});

test("用密钥登录时「去处理·推送」：没有授权就说明原因，不会顺手替它留一条", async () => {
  const ui = board();
  ui.draw(me(), [ask("push", null, "另一个")]);
  ui.run('askWanted = { action: "push", key: null }; openAsked()');
  await ui.flush();
  assert.deepEqual(ui.calls, []);
  assert.match(ui.text(ui.boxes.toast), /没有打开确认框：需要本人授权/);
});

test("任务按钮：完成（条件见 test_v5_asks.js）、打回、阻塞照常；同步可以做，要人选择或确认测试的不行", async () => {
  const task = { key: "T-007", id: 7, title: "测试", status: "approve", owner: null, implementers: "claude" };
  const ui = page(), b = ui.boxes, find = (label) => ui.buttons().find((x) => ui.text(x) === label);
  const draw = (behind) => ui.renderState({ me: me(), project_name: "demo", in_flight: { ...task, behind }, tasks: [{ ...task, behind }], flow: { target: "main" } },
    { ...auto, dirs: { "T-007": { path: "D:\\w", branch: "task/T-007", main: [] } } }, git);
  draw(null);
  assert.ok(!find("提交并完成").disabled && !find("完成").disabled);
  assert.ok(!find("打回").disabled && !find("阻塞").disabled);
  draw({ count: 1, rules: [], problem: "", held: false, can: false });
  const preview = (sync, tests) => ({ files: [], problems: [], message: "说明", tests, committed: false, merge: { target: "main", problems: [] },
    sync: { count: 1, rules: [], both: [], problem: "", choices: {}, ...sync } });
  const passed = { state: "pass", command: ["pytest"], at: "2026-12-28T00:00:00+00:00" };
  for (const [sync, tests, why] of [[{ result: "test" }, passed, null], [{ result: "test" }, null, /由本人确认已经跑过全量测试/],
    [{ result: "choose", choices: { review: "r", unrelated: "u" } }, passed, /由本人选择/]]) {
    ui.reply(preview(sync, tests));
    await find("提交并同步").click();
    assert.equal(b["commit-ok"].disabled, !!why, String(why));
    if (why) assert.match(ui.text(b["commit-problems"]), why);
    assert.ok(b["commit-tests-row"].hidden);
    b["commit-cancel"].click();
  }
});

test("历史和安全事件里写「Jarvis（代你操作）」，本人做的不变", () => {
  const ui = page();
  const says = (events) => ui.run(`trailSteps(${JSON.stringify(events)}, { key: "T-1", status: ${JSON.stringify(events.at(-1).to_status)} }).map(stepName)`);
  const event = (id, actor, action, from, to, via) => ({ id, actor, action, from_status: from, to_status: to, created_at: `2026-12-28T00:0${id}:00+00:00`, via });
  const events = [event(1, "human", "create", null, "todo", "Jarvis"), event(2, "codex", "claim", "todo", "doing"), event(3, "codex", "submit", "doing", "review"),
    event(4, "claude", "claim", "review", "reviewing"), event(5, "claude", "review_pass", "reviewing", "approve"), event(6, "human", "reject", "approve", "todo", "Jarvis")];
  assert.deepEqual([says(events)[0], says(events)[3]], ["Jarvis（代你操作）创建", "Jarvis（代你操作）打回"]);
  assert.equal(says(events.map((e) => ({ ...e, via: null })))[0], "你创建");
  const released = [events[0], events[1], event(3, "human", "handoff", "doing", "todo", "Jarvis")];
  const down = ui.run(`(() => { const e = ${JSON.stringify(released)}; return el("div", null, relayDown(trailSteps(e, { key: "T-1", status: "todo" }), new Map(), [])); })()`);
  assert.match(ui.text(down), /claim、Jarvis（代你操作） handoff/);
  const security = ui.run(`el("div", null, securityEvents({ problems: [], events: [
    { time: "2026-12-28T00:00:00+00:00", type: "key_use", detail: "推送", via: ${JSON.stringify(BAD)} },
    { time: "2026-12-27T00:00:00+00:00", type: "key_grant", detail: "打开「Jarvis」的授权：推送", via: null }] }))`);
  assert.ok(ui.text(security).includes(`使用授权${BAD}（代你操作） · 推送`) && ui.text(security).includes("密钥授权打开「Jarvis」的授权：推送"));
});
