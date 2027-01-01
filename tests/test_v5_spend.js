// node --test tests/test_v5_spend.js
// T-142 改用 API 接入：设置页的选择，额度面板里今天的费用，任务的调用记录。
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { page } = require("./v5_dom");

const BAD = "<img src=x onerror=alert(1)>";
const MEMBER = { api: false, problem: "" };
const paid = (more) => ({ api: true, problem: "", connection: 3, name: "我的 OpenAI", limit: 5, today: 0.5, unknown: 0, running: 0, left: 4.5, full: false, until: null, ...more });
const LIST = [{ id: 3, name: "我的 OpenAI", cli: "codex" }, { id: 4, name: BAD, cli: "claude" }, { id: 5, name: "备用", cli: "codex" }]
  .map((c) => ({ model: "", daily_usd: 5, prices: null, last4: "WXYZ", created: "2026-12-29T00:00:00+00:00", problem: "", ...c }));
const windows = (n) => ({ "5h": { remaining: n, reset: null }, weekly: { remaining: n, reset: null } });
const USAGE = { claude: { windows: windows(61) }, codex: { windows: windows(0), until: "2099-01-01T00:00:00Z" }, agy: { windows: windows(62) } };
const AUTO = { enabled: true, owner: true, halt: "", tasks: {}, runs: 1, daily_runs: 12, max_rounds: 3, usage: USAGE };
const STATE = { project_name: "demo", tasks: [], agents: [{ name: "claude" }, { name: "codex", limited_until: "2099-01-01T00:00:00Z", memo: "额度用完" }, { name: "agy" }] };

const all = (node) => typeof node === "string" ? [] : [node, ...Array.from(node.children).flatMap(all)];
function settings(use = MEMBER, me = null) {
  const ui = page("#settings");
  ui.run(`APIS = ${JSON.stringify({ connections: LIST })}`);
  const draw = (codex) => ui.renderState({ ...STATE, me }, { ...AUTO, api: { claude: MEMBER, codex } });
  draw(use);
  const row = (name) => all(ui.boxes["settings-sections"]).filter((n) => n.className === "quota-item").find((n) => ui.text(n).includes(name));
  const select = (name = "Codex") => all(row(name)).find((n) => n.tagName === "SELECT");
  const options = (name) => Array.from(select(name).children).map((o) => ui.text(o));
  return { ...ui, draw, row, select, options };
}

test("Claude 和 Codex 各有一个选择：默认会员登录，只列给它用的接入；Antigravity 没有", () => {
  const ui = settings();
  assert.deepEqual(ui.options("Codex"), ["会员登录（默认）", "API 接入「我的 OpenAI」", "API 接入「备用」"]);
  assert.deepEqual(ui.options("Claude"), ["会员登录（默认）", `API 接入「${BAD}」`]);
  assert.deepEqual([ui.select().value, ui.select().disabled, ui.select("Antigravity")], ["", false, undefined]);
  assert.match(ui.text(ui.row("Codex")), /会员登录 · 官方客户端.*限流至/);
});

test("切换：发给 /api/connections/use，马上显示今天的费用，不再显示会员额度和会员限流；改回也一样", async () => {
  const ui = settings();
  ui.reply(paid());
  ui.select().value = "3";
  await ui.select().onchange();
  assert.deepEqual(ui.calls, [["POST", "/api/connections/use", { cli: "codex", connection: 3 }]]);
  ui.draw(paid());
  const text = ui.text(ui.row("Codex"));
  assert.match(text, /API 接入 · 官方客户端.*正常.*API · 今天 \$0\.50 \/ \$5/);
  assert.doesNotMatch(text, /限流至|5h|周/);
  assert.equal(ui.select().value, "3");
  ui.reply(MEMBER);
  ui.select().value = "";
  await ui.select().onchange();
  assert.deepEqual(ui.calls.at(-1), ["POST", "/api/connections/use", { cli: "codex", connection: null }]);
  ui.draw(MEMBER);
  assert.match(ui.text(ui.row("Codex")), /限流至/);
});

test("没有切换成：写明原因，选回原来的；后台刷新不打断没提交的选择", async () => {
  const ui = settings(paid());
  ui.reply({ error: "任务库写不了" }, 400);
  ui.select().value = "5";
  await ui.select().onchange();
  assert.match(ui.text(ui.row("Codex")), /没有切换.*任务库写不了/);
  assert.deepEqual([ui.select().value, ui.select().disabled], ["3", false]);
  const before = ui.select().children[0];
  ui.draw(paid({ today: 0.6 }));
  assert.equal(ui.select().children[0], before);  // 选项没变就不重画
});

test("用专用密钥登录看得到，不能改", () => {
  const ui = settings(paid(), { name: "Jarvis", grants: ["push"] });
  assert.deepEqual([ui.select().value, ui.select().disabled], ["3", true]);
  assert.ok(ui.select().title);
});

test("到了上限、不能启动、选择读不出来、拿不到用量，都在设置页写明", () => {
  const ui = settings(paid({ full: true, today: 5.01, left: 0 }));
  assert.match(ui.text(ui.row("Codex")), /今天的费用到了上限.*\$5\.01 \/ \$5.*明天自动继续/);
  ui.draw(paid({ unknown: 2 }));
  assert.match(ui.text(ui.row("Codex")), /另有 2 次拿不到用量，不知道花了多少，按当时剩下的额度全部用完算/);
  assert.doesNotMatch(ui.text(ui.row("Codex")), /不再占用额度|改好后换密钥/);
  ui.draw(paid({ unknown: 2, freed: 2 }));  // 换密钥、修改接入以后（T-144）：次数照常显示
  assert.match(ui.text(ui.row("Codex")), /另有 2 次拿不到用量，不知道花了多少，是换密钥或修改接入以前的，不再占用额度/);
  ui.draw(paid({ unknown: 3, freed: 2, full: true, left: 0 }));
  assert.match(ui.text(ui.row("Codex")), /另有 3 次拿不到用量.*全部用完算（其中 2 次在换密钥或修改接入以前，不再占用额度）.*改好后换密钥，或者在「修改」里再保存一次，今天就能继续/);
  ui.draw({ api: true, problem: "费用记录 spend.db 内容损坏", connection: 3, name: "我的 OpenAI", limit: 5, full: false, until: null });
  assert.match(ui.text(ui.row("Codex")), /不能启动.*未知 \/ \$5.*费用记录 spend\.db 内容损坏/);
  ui.draw({ api: true, problem: "use-codex.json 读不了", connection: null, name: "", full: false, until: null });
  assert.match(ui.text(ui.row("Codex")), /不能启动.*未知 \/ 未知.*读不了/);
  assert.equal(ui.options("Codex").at(-1), "读不出来，请重新选");
});

test("人设的限流对 API 仍然有效，照常显示", () => {
  const ui = settings(paid({ until: "2099-05-06T00:00:00Z" }));
  assert.match(ui.text(ui.row("Codex")), /限流至/);
});

test("额度面板：改用 API 的显示「API · 今天 $x / $y」，代替 5 小时和每周额度；另外两家不变", () => {
  const ui = page("#tasks");
  const draw = (codex) => ui.renderState(STATE, { ...AUTO, api: { claude: MEMBER, codex } });
  draw(MEMBER);
  const bar = ui.boxes["quota-bar"], before = Array.from(bar.children).map(ui.text);
  assert.ok(!before.join().includes("API"));
  draw(paid({ today: 0.00004 }));
  const after = Array.from(bar.children).map(ui.text);
  assert.match(after[1], /API · 今天<\$0\.0001 \/ \$5$/);
  assert.deepEqual([after[0], after[2]], [before[0], before[2]]);
  assert.match(ui.text(ui.boxes["quota-tip"]), /Codex.*API · 今天 <\$0\.0001 \/ \$5/);
  draw(paid({ today: 0.0123, full: true, unknown: 1 }));
  assert.match(ui.text(ui.boxes["quota-tip"]), /\$0\.01 \/ \$5.*到了每日上限，不再启动，明天自动继续.*另有 1 次拿不到用量/);
});

test("任务的调用记录写明用的是会员还是哪个接入，以及费用；内容按文本显示", () => {
  const ui = page("#tasks");
  const task = { key: "T-007", id: 7, title: "x", status: "review" };
  ui.renderState({ ...STATE, tasks: [task] }, { ...AUTO, tasks: { "T-007": { rounds: 1, paused: "", logs: ["1-claude.log", "1-codex.log"], done: false,
    calls: { "1-claude.log": ["会员登录"], "1-codex.log": [`「${BAD}」· 约 $0.0123`, "「B」· 拿不到用量，按 $4.9877 算"] } } } });
  const text = ui.text(ui.run(`autoTaskItem(${JSON.stringify(task)})`));
  assert.ok(text.includes("1-claude.log：会员登录") && text.includes(`1-codex.log：「${BAD}」· 约 $0.0123；「B」· 拿不到用量，按 $4.9877 算`), text);
});

test("安全事件写成「API 接入」加改用了什么", () => {
  const ui = page();
  const node = ui.run(`el("div", null, securityEvents({ problems: [], events: [{ time: "2026-12-29T00:00:00+00:00", type: "api_use", detail: "Codex 改用会员登录", via: null }] }))`);
  assert.match(ui.text(node), /API 接入Codex 改用会员登录/);
});
