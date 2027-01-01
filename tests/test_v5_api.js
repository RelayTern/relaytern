// node --test tests/test_v5_api.js
// T-140 API 接入：设置页的添加、修改、换密钥、删除；密钥只显示最后 4 位，填过的不留在页面里；只有本人能改。
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { page } = require("./v5_dom");

const BAD = "<img src=x onerror=alert(1)>", SECRET = "Zq7".repeat(9) + "-WXYZ";  // 假密钥
const PRICES = { input: 1.25, cached: 0.125, output: 10 };
const codex = (more) => ({ id: 3, name: "我的 OpenAI", cli: "codex", model: "gpt-x", daily_usd: 5, prices: PRICES, last4: "WXYZ", created: "2026-12-29T00:00:00+00:00", problem: "", ...more });
const claude = (more) => ({ ...codex(), id: 4, name: BAD, cli: "claude", model: "", prices: null, last4: "7788", ...more });

function settings(list = [], who = null) {
  const ui = page("#settings"), box = ui.boxes["settings-sections"];
  const draw = (user = who) => ui.renderState({ me: user, project_name: "demo", tasks: [], agents: [{ name: "codex" }] });
  const set = (value) => { ui.run(`APIS = ${JSON.stringify(value && { connections: value })}`); draw(); };
  set(list);
  const all = (node) => typeof node === "string" ? [] : [node, ...Array.from(node.children).flatMap(all)];
  const form = () => ui.run("apiForm");
  const input = (name) => all(form()).find((n) => n.name === name);
  const fill = (values) => { for (const [name, value] of Object.entries(values)) input(name).value = value; };
  const row = (i) => all(ui.run("apiList")).filter((n) => n.className === "api-item")[i];
  const button = (label, where = ui.run("apiBox")) => ui.buttons(where).find((b) => ui.text(b) === label);  // 限流编辑器里也有「保存」
  return { ...ui, box, draw, set, form, input, fill, row, button, all };
}

test("列表：名字、给谁用、最后 4 位、模型、上限和单价；没有接入、读取中、读取失败、密钥解不开都写明；内容按文本显示", () => {
  const ui = settings([codex(), claude({ problem: "这个密钥现在解不开" })]);
  assert.match(ui.text(ui.row(0)), /我的 OpenAICodex.*密钥 …WXYZ · 模型 gpt-x · 每天最多 \$5每百万 token：输入 \$1\.25 · 缓存输入 \$0\.125 · 输出 \$10$/);
  assert.ok(ui.text(ui.row(1)).startsWith(BAD + "Claude Code"));
  assert.match(ui.text(ui.row(1)), /密钥 …7788 · 用原来配置的模型 · 每天最多 \$5这个密钥现在解不开$/);
  ui.set([]);
  assert.match(ui.text(ui.run("apiList")), /还没有 API 接入/);
  ui.set(null);
  assert.match(ui.text(ui.run("apiList")), /读取中/);
  ui.run('ERR.apis = "内容损坏"');
  ui.draw();
  assert.match(ui.text(ui.run("apiList")), /加载 API 接入失败：内容损坏/);
  const head = ui.text(ui.run("apiHead"));
  for (const said of ["默认用会员登录，不产生额外费用", "自动流转、项目群和通用群都用它，按量付费", "费用是估算，以官网账单为准", "Codex 中途停不了，一次调用可能超出上限",
    "拿不到用量的调用（例如中途停止的），按当时剩下的额度全部用完算", "改好后换密钥，或者在「修改」里再保存一次（充值以后也这样做），之前拿不到用量的调用就不再占用额度",
    "要大于 0，没有别的下限。本机模型不花钱的，三项都填 0.0001"]) assert.ok(head.includes(said), said);
});

test("填单价的地方写明最小能填多少、本机不花钱的模型怎么填（T-144）", () => {
  const ui = settings();
  ui.button("添加 API 接入").click();
  const said = ui.text(ui.all(ui.form()).find((n) => n.className === "api-prices"));
  assert.match(said, /单价要大于 0，不能填 0，没有别的下限，0\.000001 也可以。本机模型不花钱的：三项都填 0\.0001，每日费用上限照常填，例如 1。/);
});

test("正在使用的写明，不能删除，原因写在按钮上；没在用的照常能删", () => {
  const ui = settings([codex(), claude()]);
  ui.renderState({ project_name: "demo", tasks: [], agents: [{ name: "codex" }] }, { api: { claude: { api: false, problem: "" }, codex: { api: true, problem: "", connection: 3 } } });
  assert.match(ui.text(ui.row(0)), /正在使用/);
  assert.doesNotMatch(ui.text(ui.row(1)), /正在使用/);
  const [mine, other] = [0, 1].map((i) => ui.button("删除", ui.row(i)));
  assert.deepEqual([mine.disabled, mine.title, other.disabled, other.title], [true, "Codex 正在用它，要先改回会员登录", false, ""]);
});

test("添加：选 Codex 才有单价；空着的金额传 null，由后台写明哪一项；失败时内容留着，成功后表单整个去掉", async () => {
  const ui = settings();
  ui.button("添加 API 接入").click();
  assert.deepEqual([ui.focused().name, ui.input("api-key").type, ui.input("api-key").autocomplete, ui.input("api-cli").value], ["api-name", "password", "new-password", "claude"]);
  const prices = () => ui.all(ui.form()).find((n) => n.className === "api-prices");
  assert.ok(prices().hidden);
  ui.input("api-cli").value = "codex";
  ui.input("api-cli").onchange();
  assert.ok(!prices().hidden);
  ui.fill({ "api-name": "我的 OpenAI", "api-key": SECRET, "api-model": "gpt-x", "api-input": "1.25", "api-output": "10" });
  ui.reply({ error: "每日费用上限：要填大于 0 的数字" }, 400);
  await ui.button("保存").click();
  const sent = { name: "我的 OpenAI", cli: "codex", key: SECRET, model: "gpt-x", daily_usd: null, prices: { input: 1.25, cached: null, output: 10 } };
  assert.deepEqual(ui.calls, [["POST", "/api/connections", sent]]);
  assert.match(ui.text(ui.form()), /没有保存：每日费用上限：要填大于 0 的数字/);
  ui.draw();  // 后台刷新不打断输入
  assert.equal(ui.input("api-key").value, SECRET);
  ui.fill({ "api-daily": "5", "api-cached": "0.125" });
  ui.reply({ connections: [codex()] });
  await ui.button("保存").click();
  assert.deepEqual(ui.calls[1][2], { ...sent, daily_usd: 5, prices: PRICES });
  assert.equal(ui.form().children.length, 0);
  assert.match(ui.text(ui.row(0)), /…WXYZ/);
  assert.ok(!ui.text(ui.box).includes(SECRET));
});

test("给 Claude Code 用的不传单价，就算先选 Codex 填过", async () => {
  const ui = settings();
  ui.button("添加 API 接入").click();
  ui.fill({ "api-name": "A", "api-key": SECRET, "api-daily": "2", "api-input": "1" });
  ui.reply({ connections: [claude()] });
  await ui.button("保存").click();
  assert.deepEqual(ui.calls[0][2], { name: "A", cli: "claude", key: SECRET, model: "", daily_usd: 2, prices: null });
});

test("修改带出原来的内容，没有密钥框，也不能改给谁用；换密钥只有一个空的密钥框", async () => {
  const ui = settings([codex(), claude()]);
  ui.button("修改", ui.row(0)).click();
  assert.deepEqual(["api-name", "api-model", "api-daily", "api-input", "api-cached", "api-output"].map((n) => String(ui.input(n).value)), ["我的 OpenAI", "gpt-x", "5", "1.25", "0.125", "10"]);
  assert.deepEqual([ui.input("api-key"), ui.input("api-cli")], [undefined, undefined]);
  ui.fill({ "api-model": "" });
  ui.reply({ connections: [codex({ model: "" }), claude()] });
  await ui.button("保存").click();
  assert.deepEqual(ui.calls, [["POST", "/api/connections/3/edit", { name: "我的 OpenAI", model: "", daily_usd: 5, prices: PRICES }]]);
  ui.button("换密钥", ui.row(1)).click();
  assert.deepEqual([ui.focused().name, ui.input("api-key").value, ui.input("api-name")], ["api-key", "", undefined]);
  ui.fill({ "api-key": SECRET });
  ui.reply({ connections: [codex(), claude({ last4: "WXYZ" })] });
  await ui.button("保存").click();
  assert.deepEqual(ui.calls[1], ["POST", "/api/connections/4/key", { key: SECRET }]);
  assert.equal(ui.form().children.length, 0);
});

test("取消、离开设置页以后，没保存的密钥不留在页面里；连点保存只发一次", async () => {
  for (const leave of [(ui) => ui.button("取消").click(), (ui) => ui.navigate("#tasks")]) {
    const ui = settings();
    ui.button("添加 API 接入").click();
    ui.fill({ "api-key": SECRET });
    leave(ui);
    assert.equal(ui.form().children.length, 0);
  }
  const ui = settings([codex()]);
  ui.button("换密钥").click();
  const answer = ui.hold(), save = ui.button("保存");
  save.click();
  save.click();
  assert.ok(save.disabled && ui.button("取消").disabled);
  await answer({ connections: [codex()] });
  assert.equal(ui.calls.length, 1);
});

test("删除要先确认，默认焦点在取消；失败时写明原因；删除后列表里没有了", async () => {
  const ui = settings([claude()]);
  ui.button("删除").click();
  assert.deepEqual([ui.topDialog(), ui.text(ui.boxes["apidel-name"]), ui.focused().id, ui.calls.length], ["apidel-dialog", BAD, "apidel-cancel", 0]);
  ui.reply({ error: "被别的程序占用" }, 400);
  await ui.boxes["apidel-ok"].click();
  assert.match(ui.text(ui.boxes["apidel-error"]), /删除失败：被别的程序占用/);
  assert.ok(ui.row(0));
  ui.reply({ connections: [] });
  await ui.boxes["apidel-ok"].click();
  assert.deepEqual(ui.calls.at(-1), ["POST", "/api/connections/4/delete", {}]);
  assert.ok(!ui.boxes["apidel-dialog"].open && !ui.row(0));
});

test("用专用密钥登录：看得到列表，没有修改、换密钥、删除；添加换成「请本人处理」，只留一条、不打开表单", async () => {
  const me = { name: "Jarvis", grants: ["push", "limits"] }, ui = settings([codex()], me);
  assert.match(ui.text(ui.row(0)), /…WXYZ/);
  assert.deepEqual(ui.buttons(ui.row(0)), []);
  const button = ui.button("添加 API 接入 · 请本人处理");
  ui.reply({ asks: [{ id: 1, via: "Jarvis", action: "api", name: "管理 API 接入", task: null, missing: "只有本人能做", at: "2026-12-29T01:00:00+00:00" }] });
  await button.click();
  assert.deepEqual(ui.calls, [["POST", "/api/asks", { action: "api", task: null }]]);
  assert.equal(ui.form().children.length, 0);
  assert.ok(ui.button("添加 API 接入 · 已请本人处理").disabled);
});

const TRY = ["POST", "/api/connections/3/try", {}];
async function tried(answer, status) {  // 点「试一下」并确认，后台回应 answer
  const ui = settings([codex(), claude()]);
  ui.button("试一下", ui.row(0)).click();
  ui.reply(answer, status);
  await ui.boxes["apitry-ok"].click();
  return ui;
}

test("试一下：先写明会花钱，确认了才发；进行中写明，不能取消，不重复发；成功显示回答、用量、费用和用时", async () => {
  const ui = settings([codex(), claude()]);
  ui.button("试一下", ui.row(1)).click();
  assert.deepEqual([ui.topDialog(), ui.text(ui.boxes["apitry-name"]), ui.text(ui.boxes["apitry-cli"]), ui.focused().id], ["apitry-dialog", BAD, "Claude Code", "apitry-cancel"]);
  ui.boxes["apitry-cancel"].click();
  assert.deepEqual([ui.boxes["apitry-dialog"].open, ui.calls.length], [false, 0]);
  ui.button("试一下", ui.row(0)).click();
  const answer = ui.hold(), ok = ui.boxes["apitry-ok"];
  ok.click();
  ok.click();
  assert.ok(ok.disabled && ui.boxes["apitry-cancel"].disabled && ui.text(ok) === "正在试…");
  await answer({ ok: true, text: BAD, usage: { input_tokens: 1000, cached_input_tokens: 400, output_tokens: 10 }, cost_usd: 0.0009, duration_ms: 3210 });
  assert.deepEqual(ui.calls.filter((c) => c[0] === "POST"), [TRY]);
  assert.ok(!ui.boxes["apitry-dialog"].open);
  assert.ok(ui.text(ui.row(0)).endsWith(`试一下成功 回答：${BAD}输入 1000 token · 输出 10 token · 费用约 $0.0009 · 用时 3 秒`), ui.text(ui.row(0)));
  assert.ok(!ui.text(ui.row(1)).includes("试一下成功"));
});

test("没有用量、费用很小时照实写", async () => {
  assert.match((ui => ui.text(ui.row(0)))(await tried({ ok: true, text: "成功", usage: null, cost_usd: null, duration_ms: 900 })), /输入 未知 token · 输出 未知 token · 费用未知，请看官网的用量页 · 用时 1 秒/);
  assert.match((ui => ui.text(ui.row(0)))(await tried({ ok: true, text: "成功", usage: { input_tokens: 1, output_tokens: 0 }, cost_usd: 0.000001, duration_ms: 900 })), /输出 0 token · 费用不到 \$0\.0001/);
});

test("试一下失败：密钥错误、余额不足、超时都在这一行写明原因和原文；没有启动时写在确认框里", async () => {
  for (const reason of ["密钥错误：官网不认这个密钥", "余额不足：这个账号没有可用的额度", "超时：等了太久没有回答"]) {
    const ui = await tried({ ok: false, reason, detail: `401 ${BAD}` }), text = ui.text(ui.row(0));
    assert.ok(text.includes(`试一下失败。${reason}`) && text.includes(`原文：401 ${BAD}`) && text.includes("以官网的用量页为准"), text);
    assert.ok(!ui.boxes["apitry-dialog"].open);
  }
  const ui = await tried({ error: "Codex 的版本是 0.1.0，太旧，没有启动。" }, 400);
  assert.ok(ui.boxes["apitry-dialog"].open);
  assert.equal(ui.text(ui.boxes["apitry-error"]), "没有试成：Codex 的版本是 0.1.0，太旧，没有启动。");
  assert.ok(!ui.text(ui.row(0)).includes("试一下失败"));
});

test("换密钥、修改以后去掉上次的结果；等的时间比后台的上限长", async () => {
  for (const label of ["换密钥", "修改"]) {
    const ui = await tried({ ok: false, reason: "密钥错误", detail: "x" });
    assert.match(ui.text(ui.row(0)), /试一下失败/);
    ui.button(label, ui.row(0)).click();
    ui.reply({ connections: [codex()] });
    await ui.button("保存").click();
    assert.doesNotMatch(ui.text(ui.row(0)), /试一下失败/);
  }
  assert.deepEqual(["/api/connections/3/try", "/api/connections/3/key"].map((p) => page().run(`writeLimit("${p}")`)), [600, 15]);
});

test("用专用密钥登录没有「试一下」", () => {
  const ui = settings([codex()], { name: "Jarvis", grants: ["push"] });
  assert.equal(ui.button("试一下"), undefined);
});

test("安全事件写成「API 接入」加做了什么", () => {
  const ui = page();
  const node = ui.run(`el("div", null, securityEvents({ problems: [], events: [{ time: "2026-12-29T00:00:00+00:00", type: "api_key", detail: "更换 API 接入「A」的密钥", via: null }] }))`);
  assert.match(ui.text(node), /API 接入更换 API 接入「A」的密钥/);
});
