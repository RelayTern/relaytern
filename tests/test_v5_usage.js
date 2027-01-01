"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { page } = require("./v5_dom");

function nodes(node, tag) {
  return typeof node === "string" ? [] :
    [...(node.tagName === tag ? [node] : []), ...Array.from(node.children).flatMap(n => nodes(n, tag))];
}

const at = Date.now() / 1000, reset = "2030-02-09T12:30:00Z";
const windows = (short, week) => ({ "5h": { remaining: short, reset }, weekly: { remaining: week } });
const usage = {
  codex: { at, windows: windows(19.7, 20), stale: true },
  claude: { at, error: "命令失败" },
  agy: { at, windows: windows(0, 0.1), others: { "Claude and GPT models": windows(100, 100) } },
};
const state = { project_name: "cgm", agents: Object.keys(usage).map(name => ({ name })),
  tasks: [{ id: 1, key: "T-001", title: "测试", status: "todo" }] };
const auto = { usage, owner: true, tasks: {}, starts: {}, assignments: {
  "T-001": { implementer: "codex", reviewer: "agy", can_implement: true, can_review: true },
} };

test("工作台展示两个窗口和时间，未知有原因，设置里也能查看其他模型组", () => {
  const ui = page("#settings"), { boxes, text } = ui;
  ui.renderState(state, auto);
  const [codex, claude, agy] = boxes.agents.children;
  // 右栏每家两条直接列出（T-087），细节见 test_v5_steady.js
  const values = card => nodes(card, "B").slice(1);  // 第一个 b 是名字
  assert.deepEqual(values(codex).map(n => [text(n), n.className]), [["19%", "usage-low"], ["20%", ""]]);
  assert.equal(values(agy)[0].className, "usage-empty");
  assert.deepEqual(values(claude).map(text), ["查询失败", "查询失败"]);
  assert.ok(text(codex).includes(ui.run('fmtShortTime("' + reset + '")') + " 重置"));
  assert.match(text(codex), /5 小时19%.*每周20%.*重置时间未知.*可能过期.*数据时间 .+/);
  assert.match(text(claude), /本次查询失败：命令失败/);
  assert.doesNotMatch(text(claude), /%/);
  assert.match(text(agy), /5 小时0%.*每周<1%.*Gemini Models/);
  assert.match(text(nodes(agy, "DETAILS")[0]), /Claude and GPT models.*100%/);
  assert.match(text(boxes["settings-sections"]), /Claude and GPT models.*100%/);
  ui.renderState(state, { ...auto, usage: { codex: { at, windows: {
    "5h": { error: "usedPercent 缺失或无效" }, weekly: { remaining: 93 } } } } });
  assert.match(text(boxes.agents.children[0]), /5 小时未知.*每周93%.*5 小时 未知（usedPercent 缺失或无效）/);
  assert.doesNotMatch(text(boxes.agents.children[0]), /可能过期/);
});

test("Claude 还没运行过：到处都写「第一次运行后显示」，不写查询失败和事件名（T-154）", () => {
  const ui = page("#settings"), { boxes, text } = ui;
  ui.renderState(state, { ...auto, usage: { ...usage, claude: { note: "第一次运行后显示" } } });
  const card = text(boxes.agents.children[1]);
  assert.match(card, /额度第一次运行后显示/);
  assert.match(text(boxes["quota-bar"].children[0]), /第一次运行后显示$/);
  assert.match(text(boxes["settings-sections"]), /额度第一次运行后显示/);
  for (const seen of [card, text(boxes["quota-bar"].children[0]), text(boxes["settings-sections"])]) assert.doesNotMatch(seen, /查询失败|rate_limit_event|undefined/);
});

test("查询失败保留上次数字、数据时间和原因；已重置的窗口不显示旧数字；从没成功显示未知", () => {
  const ui = page("#settings"), { boxes, text } = ui;
  ui.renderState(state, { ...auto, usage: {
    codex: { at, checked: at + 600, error: "查询超时", windows: windows(42, 60) },
    claude: { checked: at, error: "Claude 命令失败，未收到额度事件" },
    agy: { at, windows: { "5h": { reset, expired: true }, weekly: { remaining: 70 } } },
  } });
  const [codex, claude, agy] = boxes.agents.children;
  assert.match(text(codex), /5 小时42%.*每周60%.*本次查询失败：查询超时.*数据时间 .+/);
  assert.match(text(claude), /5 小时查询失败每周查询失败.*Claude 命令失败，未收到额度事件/);
  assert.match(text(agy), /5 小时已重置等待更新每周70%/);
  assert.doesNotMatch(text(agy), /本次查询失败/);
  assert.match(text(boxes["settings-sections"]), /查询失败（显示上次数据）/);
});

test("新建和修改分工分别标黄、标红，20% 不标黄，旧 agy 分工显示但禁选，刷新不改选人", () => {
  const ui = page("#tasks"), { boxes, text } = ui;
  const impl = boxes["nt-impl"], review = boxes["nt-reviewer"];
  impl.value = "codex";
  review.value = "agy";
  review.append({ value: "auto" }, { value: "agy" });
  ui.renderState(state, auto);
  const alerts = n => nodes(n, "B").map(b => b.className);
  assert.deepEqual(alerts(boxes["nt-impl-usage"]), ["usage-low", ""]);
  assert.deepEqual(alerts(boxes["nt-reviewer-usage"]), ["usage-empty", "usage-low"]);
  assert.match(text(boxes["nt-impl-usage"]), /可能过期/);
  const [first, second] = nodes(boxes["task-groups"], "SELECT");
  assert.equal(first.value, "codex");
  assert.equal(second.value, "agy");
  assert.equal(second.children[3].className, "usage-empty");
  assert.ok(second.children[3].disabled);
  assert.match(text(second.children[3]), /后台只读命令待修复/);
  assert.match(text(boxes["task-groups"]), /剩余 5 小时 0% · 每周 <1%/);
  assert.equal(review.value, "agy");
  review.value = "claude";
  review.onchange();
  assert.match(text(boxes["nt-reviewer-usage"]), /未知 · 命令失败/);
  assert.deepEqual(ui.calls, []);
});
