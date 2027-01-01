// node --test tests/test_v5_right.js
// T-076：右栏的大号计时（已等多久取自任务事件）、右栏收起后的摘要、没有待处理事项时的一行字；左栏、待你处理、当前任务、操作、额度和交付功能都还在。
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { html, page, storage, styles } = require("./v5_dom");

const T0 = Date.parse("2026-01-01T09:00:00+00:00"), MIN = 60000, HOUR = 60 * MIN;
const at = (ms) => new Date(T0 + ms).toISOString();
const events = [  // 打回过一次：第二轮在 2 小时处进入待人工确认
  { id: 1, actor: "human", from_status: null, to_status: "todo", created_at: at(0) },
  { id: 2, actor: "claude", from_status: "todo", to_status: "doing", created_at: at(MIN) },
  { id: 3, actor: "claude", from_status: "doing", to_status: "review", created_at: at(10 * MIN) },
  { id: 4, actor: "codex", from_status: "review", to_status: "reviewing", created_at: at(11 * MIN) },
  { id: 5, actor: "codex", from_status: "reviewing", to_status: "approve", created_at: at(20 * MIN) },
  { id: 6, actor: "human", from_status: "approve", to_status: "todo", created_at: at(30 * MIN) },
  { id: 7, actor: "claude", from_status: "todo", to_status: "doing", created_at: at(40 * MIN) },
  { id: 8, actor: "claude", from_status: "doing", to_status: "review", created_at: at(60 * MIN) },
  { id: 9, actor: "codex", from_status: "review", to_status: "reviewing", created_at: at(70 * MIN) },
  { id: 10, actor: "codex", from_status: "reviewing", to_status: "approve", created_at: at(120 * MIN) },
];
const until = (id) => events.filter((e) => e.id <= id);

function detail(ui, list) {  // 在途任务详情读到了
  ui.run(`D = ${JSON.stringify({ task: { id: 7 }, events: list, notes: [] })}; render()`);
}
function clock(ui, ms) {
  ui.run(`updateClock(${T0 + ms})`);
  const b = ui.boxes;
  return b.clock.hidden ? null : [ui.text(b["clock-label"]), ui.text(b["run-time"])];
}

test("等人确认时显示已等多久，从任务事件里最近一次进入「待人工确认」算起", () => {
  const ui = page();
  ui.show("approve");
  assert.equal(clock(ui, 3 * HOUR), null);  // 任务事件还没读到：不拿别的时间代替
  detail(ui, events);
  assert.deepEqual(clock(ui, 2 * HOUR + 7000), ["已等你", "7 秒"]);
  assert.deepEqual(clock(ui, 2 * HOUR + 65000), ["已等你", "1 分 5 秒"]);
  assert.deepEqual(clock(ui, 3 * HOUR + 12 * MIN), ["已等你", "1 小时 12 分"]);
  assert.deepEqual(clock(ui, 29 * HOUR), ["已等你", "1 天 3 小时"]);
  assert.deepEqual(clock(ui, HOUR), ["已等你", "0 秒"]);  // 本机时钟比服务器慢时不显示负数
  assert.match(styles(html), /#run-time \{ font-size: calc\(24px \* var\(--fs-scale\)\);/);
});

test("其他阶段写这一段用了多久；有调用在跑时写已运行；没有在途任务时不显示", () => {
  const ui = page();
  for (const [status, id, label, ms, text] of [["doing", 7, "实现已用", 45 * MIN, "5 分 0 秒"], ["review", 8, "已等待评审", 62 * MIN, "2 分 0 秒"],
    ["reviewing", 9, "评审已用", 71 * MIN, "1 分 0 秒"]]) {
    ui.show(status);
    detail(ui, until(id));
    assert.deepEqual(clock(ui, ms), [label, text], status);
  }
  ui.show("doing", { interrupted: "T-007", interruption: { agent: "claude", since: at(0) } });
  detail(ui, until(7));
  assert.deepEqual(clock(ui, 45 * MIN), ["已中断 · 实现已用", "5 分 0 秒"]);
  ui.show("doing", { running: { task: "T-007", agent: "claude", role: "implement", round: 1, since: at(41 * MIN) } });
  assert.deepEqual(clock(ui, 45 * MIN), ["已运行", "4 分 0 秒"]);
  assert.equal(ui.text(ui.boxes["run-job"]), "Claude · 返工实现");  // 任务号就在上面一行，不再重复
  ui.show(null);
  assert.equal(clock(ui, 45 * MIN), null);
});

test("右栏收起后群聊上方显示任务号、状态、时长和审查入口；展开右栏或没有任务时不显示", () => {
  const ui = page("", storage()), b = ui.boxes, mini = b.mini;
  ui.show("approve", {});
  detail(ui, events);
  assert.ok(mini.hidden);
  b["right-handle"].click();
  assert.ok(!mini.hidden);
  ui.run(`updateClock(${T0 + 3 * HOUR})`);
  const line = () => ["mini-key", "mini-title", "mini-state", "mini-time"].map((id) => ui.text(b[id]));
  assert.deepEqual(line(), ["T-007", "测试", "● 等你确认", "已等你 1 小时 0 分"]);
  assert.ok(!b["mini-review"].hidden);
  assert.equal(b["mini-review"].href, "#review/T-007");
  const job = { task: "T-007", agent: "codex", role: "review", round: 1, since: at(0) };
  for (const [status, auto, state] of [
    ["doing", {}, "● 实现中"], ["review", {}, "● 待评审"], ["reviewing", { running: job }, "● Codex 评审中"], ["doing", { running: { ...job, role: "first" } }, "● Codex 实现中"],
    ["doing", { interrupted: "T-007" }, "● 已中断，需要释放并继续"], ["review", { tasks: { "T-007": { paused: "评审失败" } } }, "● 已暂停"],
    ["approve", { running: { ...job, role: "test", agent: "nexus" } }, "● 全量测试运行中"], ["approve", { tests: { "T-007": null } }, "● 全量测试还没有通过"],
    ["approve", { tests: { "T-007": { stale: true } } }, "● 全量测试结果已作废"], ["approve", { tests: { "T-007": { passed: 3 } } }, "● 等你确认"]]) {
    ui.show(status, auto);
    assert.equal(ui.text(b["mini-state"]), state);
    assert.equal(b["mini-review"].hidden, status !== "approve", state);
  }
  ui.show(null);
  assert.ok(mini.hidden);
  ui.show("approve");
  assert.ok(!mini.hidden);
  b["right-handle"].click();
  assert.ok(mini.hidden);
  // 1200px 以下右栏不会收起，摘要也不显示：默认 display: none，只在收起规则里打开
  const css = styles(html);
  assert.match(css, /\n  \.mini \{ display: none;/);
  assert.match(css, /\.app\.right-collapsed \.mini:not\(\[hidden\]\) \{ display: flex; \}/);
  assert.match(html, /<section id="attention"[\s\S]*<div id="mini"[\s\S]*<iframe id="chat"/);
});

test("没有待处理事项时留一行；没读到时照实写，不写成没事", async () => {
  const ui = page("", undefined, false), box = ui.boxes.attention, line = () => ui.text(box);
  ui.run("render()");
  assert.equal(line(), "待你处理读取中…");
  ui.show("doing", {});
  assert.equal(line(), "待你处理没有等你处理的事");
  assert.ok(!box.hidden);
  ui.run('H = { projects: [{ name: "shop", status: "running" }, { name: "off", status: "stopped" }] }; renderAttention()');
  assert.equal(line(), "待你处理本项目没有等你处理的事，正在读取其他项目…");
  ui.run('remoteProjects = new Map([["shop", [{ tasks: [] }, { tasks: {} }, ""]]]); renderAttention()');
  assert.equal(line(), "待你处理没有等你处理的事");
  ui.run("remoteProjects = new Map()");
  ui.reply({ error: "总入口没有响应" }, 503);
  await ui.run("loadHub()");
  assert.equal(line(), "待你处理本项目没有等你处理的事，读不到其他项目");
  ui.reply({}, 404);  // 独立看板没有总入口：不算读取失败
  await ui.run("loadHub()");
  assert.equal(line(), "待你处理没有等你处理的事");
  ui.run('S = null; ERR.state = "后台停了"; renderAttention()');
  assert.match(line(), /^1待你处理.*读取失败 · 后台停了查看设置$/);
});

test("没有在途任务时可以直接新建任务或看待领取的任务", () => {
  const ui = page(), b = ui.boxes;
  ui.show(null);
  assert.equal(ui.text(b.task), "当前没有在途任务，写入锁空闲新建任务看待领取的任务");
  ui.buttons(b.task).find((x) => ui.text(x) === "新建任务").click();
  assert.equal(ui.location.hash, "#tasks");
  assert.ok(!b.newtask.hidden && !b["task-view"].hidden);
});

test("左右栏和「待你处理」不再套卡片，块之间用细线分开", () => {
  const right = html.match(/<section class="right"[\s\S]*?<\/section>/)[0], left = html.match(/<aside class="left" id="workspace"[\s\S]*?<\/aside>/)[0];
  for (const part of [left, right, html.match(/<section id="attention"[^>]*>/)[0]]) assert.doesNotMatch(part, /class="[^"]*\bcard\b/);
  assert.match(styles(html), /\.sec \+ \.sec \{ border-top: 1px solid var\(--border\);/);
});

test("功能对照表 L、N、T、A、Q、R 开头的功能都还在", () => {
  const rows = {
    L01: /id="new-session"/, L02: /<dialog id="session-dialog"[\s\S]*?maxlength="30"/, L03: /disclosure\("项目"/, L04: /function hubLinks\(/, L05: /id="proj-name"[\s\S]*?id="proj-port"/,
    L06: /disclosure\("会话"/, L07: /onclick: \(\) => switchGroup\(g\.id\)/, L08: /class: "sess-del"/, L09: /<dialog id="sessdel-dialog"/, L10: /disclosure\("通用群"/, L11: /general\.map\(row\)/,
    L12: /"通用群在总入口"/, L13: /id="safety-badge"/, L14: /Agent 在线/, L15: /nexus:v5:\$\{foldProject\}/, L16: /function savedSession\(/, L17: /读不到群聊/, L20: /群聊成员只读 · 改代码走任务/,
    N01: /class: "num"/, N02: /待人工确认 · /, N03: /已暂停 · /, N04: /已中断 · 需要释放并继续/, N05: /自动流转停下 · /, N06: /读取失败 · /, N07: /"查看任务" : "查看设置"/, N08: /setTimeout\(loadHub, .*10000\)/,
    N09: /没有等你处理的事/,
    T01: /id="run-job"/, T02: /id="run-time"/, T03: /id="run-log"/, T04: /id="task-head"/, T05: /第 \$\{pos\} \/ \$\{steps\.length\} 段/, T06: /write\("step-time"/, T07: /自动 \$\{t \? t\.rounds : 0\}/, T08: /"已中断"/,
    T09: /unconfigured\(\) \? "" : A\?\.halt;[\s\S]*?\bhalt \|\| null\);/, T10: /全量测试运行中 · 已用/, T11: /全量测试还没有通过/, T12: /结果已作废/, T13: /全量测试通过/, T15: /当前没有在途任务/, T16: /读不到任务详情/,
    A01: /查看交接包/, A02: /复制指令/, A03: /释放并继续/, A04: /"释放", "release"/, A05: /审查改动/, A06: /运行全量测试/, A07: /提交并完成/, A08: /"完成", "done"/, A09: /"打回", "reject"/,
    A10: /"阻塞", "block"/, A11: /"解除阻塞", "unblock"/, A12: /test-block/, A13: /完成后自动解锁/, A14: /function pauseInfo\(/, A15: /<dialog id="reason-dialog"/, A16: /id="commit-files"/,
    A17: /id="commit-msg"/, A18: /我已跑过全量测试/, A19: /id="commit-problems"/, A20: /<dialog id="force-dialog"/, A21: /function updateOk\(/,
    Q01: /id="agents-count"/, Q02: /class: "av"/, Q03: /"实现方"[\s\S]*?"评审方"/, Q04: /限流至/, Q05: /已用 \$\{elapsed\(st\.task\.claimed_at\)\}/, Q06: /\["5h", "5 小时"\]/, Q07: /\["weekly", "每周"\]/,
    Q08: / · 重置 /, Q09: /usage-low/, Q10: /本次查询失败/, Q11: /已重置，等待更新/, Q12: /可能过期/, Q13: /额度未知/, Q14: /数据时间 /, Q15: /class: "usage-fold"/,
    R01: /\$\{P\.branch\} → /, R02: /待推送 \$\{P\.ahead\}/, R03: /落后上游/, R04: /`问题：/, R05: /id="push-btn"/, R06: /class: "models"/, R07: /已完成任务/, R08: /评审意见/, R09: /自动轮数/,
  };
  for (const [id, re] of Object.entries(rows)) assert.match(html, re, id);
  // 点一下就能到的操作没有变成两步：右栏每个状态的按钮都直接列在页面上，不放进菜单
  const ui = page();
  ui.show("approve", { owner: true, tasks: {}, tests: { "T-007": null } });
  assert.deepEqual(ui.buttons().map(ui.text), ["提交并完成", "完成", "运行全量测试", "查看交接包", "复制指令", "打回", "阻塞"]);
  // 标题点开就是详情
  ui.reply({ task: ui.task, notes: [], events: [], packet: "" });
  ui.buttons(ui.boxes["task-head"])[0].click();
  assert.deepEqual(ui.calls.at(-1).slice(0, 2), ["GET", "/api/tasks/7"]);
});
