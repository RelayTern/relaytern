// node --test tests/test_v5_compat.js
// T-143 接入兼容接口的其他模型：设置页的接口地址和确认，任务卡和右栏的实际模型名，「实现和评审是同一个模型」的提示。
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { page } = require("./v5_dom");

const BAD = "<img src=x onerror=alert(1)>", SECRET = "Zq7".repeat(9) + "-WXYZ";  // 假密钥
const URL = "https://models.example.invalid/v1", HERE = "http://127.0.0.1:11434", SAME = "实现和评审是同一个模型";
const PRICES = { input: 1.25, cached: 0.125, output: 10 };
const item = (more) => ({ id: 3, name: "其他模型", cli: "claude", model: "coder", daily_usd: 5, prices: PRICES, last4: "WXYZ", created: "2026-12-29T00:00:00+00:00", problem: "", base_url: URL, ...more });
const all = (node) => typeof node === "string" ? [] : [node, ...Array.from(node.children).flatMap(all)];

function settings(list = [], auto = {}) {
  const ui = page("#settings");
  ui.run(`APIS = ${JSON.stringify({ connections: list })}`);
  ui.renderState({ me: null, project_name: "demo", tasks: [], agents: [{ name: "codex" }] }, auto);
  const form = () => ui.run("apiForm"), find = (test) => all(form()).find(test);
  const input = (name) => find((n) => n.name === name);
  const fill = (values) => { for (const [name, value] of Object.entries(values)) { input(name).value = value; input(name).oninput?.(); } };
  const pick = (cli) => { input("api-cli").value = cli; input("api-cli").onchange(); };
  const button = (label) => ui.buttons(ui.run("apiBox")).find((b) => ui.text(b) === label);
  const hidden = () => ["api-prices", "api-address"].map((name) => !!find((n) => n.className === name).hidden);
  return { ...ui, form, input, fill, pick, button, hidden, list: () => ui.text(ui.run("apiList")), head: () => ui.text(ui.run("apiHead")) };
}

test("填了接口地址才出现说明、确认和单价；说明按给谁用写要哪种接口", () => {
  const ui = settings();
  ui.button("添加 API 接入").click();
  assert.deepEqual(ui.hidden(), [true, true]);
  ui.fill({ "api-url": URL });
  assert.deepEqual(ui.hidden(), [false, false]);
  const text = ui.text(ui.form());
  assert.ok(text.includes("代码和对话会发送给这个地址的服务方。其他模型的效果和工具调用能力不保证。"), text);
  assert.match(text, /和 Anthropic 兼容的接口.*\/v1\/messages/);
  ui.pick("codex");
  assert.match(ui.text(ui.form()), /要提供 Responses 接口.*\/responses/);
  ui.fill({ "api-url": "  " });
  assert.deepEqual(ui.hidden(), [false, true]);  // Codex 官方接入也有单价
});

test("没有勾选确认时不发请求；勾选以后带上地址、确认和单价", async () => {
  const ui = settings();
  ui.button("添加 API 接入").click();
  ui.fill({ "api-name": "A", "api-url": ` ${URL} `, "api-key": SECRET, "api-model": "coder", "api-daily": "2", "api-input": "1.25", "api-cached": "0.125", "api-output": "10" });
  await ui.button("保存").click();
  assert.equal(ui.calls.length, 0);
  assert.match(ui.text(ui.form()), /没有保存：要先勾选「我知道了，发送给这个地址」/);
  ui.input("api-agree").checked = true;
  ui.reply({ connections: [item()] });
  await ui.button("保存").click();
  assert.deepEqual(ui.calls, [["POST", "/api/connections", { name: "A", model: "coder", daily_usd: 2, prices: PRICES, cli: "claude", key: SECRET, base_url: URL, confirmed: true }]]);
  assert.equal(ui.form().children.length, 0);
});

test("修改时地址只能看，单价照样能改；换密钥时本机的写明可以不填", async () => {
  const ui = settings([item({ base_url: HERE, last4: "" })]);
  ui.button("修改").click();
  assert.equal(ui.input("api-url"), undefined);
  assert.ok(ui.text(ui.form()).includes(`接口地址 ${HERE}。地址不能改，要换就另外添加一个。`));
  ui.fill({ "api-output": "8" });
  ui.reply({ connections: [item({ base_url: HERE, last4: "" })] });
  await ui.button("保存").click();
  assert.deepEqual(ui.calls, [["POST", "/api/connections/3/edit", { name: "其他模型", model: "coder", daily_usd: 5, prices: { ...PRICES, output: 8 } }]]);
  ui.button("换密钥").click();
  assert.match(ui.text(ui.form()), /本机的接口可以不填/);
  const remote = settings([item({ base_url: "http://127.0.0.1.example.invalid" })]);
  remote.button("换密钥").click();
  assert.doesNotMatch(remote.text(remote.form()), /可以不填/);
});

test("列表写明接口地址和单价；没有密钥的写明；官方的不写地址", () => {
  const text = settings([item({ base_url: BAD, last4: "" })]).list();
  assert.ok(text.includes(`接口地址 ${BAD}`) && text.includes("没有密钥 · 模型 coder") && text.includes("输入 $1.25"), text);
  assert.doesNotMatch(settings([item({ base_url: "", prices: null })]).list(), /接口地址|没有密钥/);
});

test("两家的接入填了同一个模型：设置页提示", () => {
  assert.ok(settings([], { same_model: true }).head().includes(SAME));
  assert.ok(!settings([], { same_model: false }).head().includes(SAME));
});

const task = (status = "review") => ({ key: "T-007", id: 7, title: "x", status });
const models = { implement: { agent: "claude", model: BAD }, review: { agent: "codex", model: "" } };
function card(auto, status) {
  const ui = page("#tasks"), A = { enabled: true, owner: true, halt: "", runs: 1, daily_runs: 12, max_rounds: 3, tasks: {}, ...auto };
  ui.renderState({ project_name: "demo", tasks: [task(status)], agents: [] }, A);
  return ui.text(ui.run(`el("div", null, modelInfo(${JSON.stringify(task(status))}))`));
}
const ran = (more) => ({ tasks: { "T-007": { rounds: 1, paused: "", logs: [], done: false, ...more } } });

test("任务卡写明实现和评审实际用的模型；正在运行的以这次为准；没有记录的不写", () => {
  assert.equal(card(ran({ models, same_model: false })), `自动调用的模型：实现 Claude · ${BAD}；评审 Codex · 默认模型`);
  assert.equal(card(ran({})), "");
  assert.equal(card({ running: { task: "T-007", role: "implement", agent: "codex", model: "coder" } }), "自动调用的模型：实现 Codex · coder");
  assert.equal(card({ ...ran({ models }), running: { task: "T-007", role: "review", agent: "claude", model: "m" } }), `自动调用的模型：实现 Claude · ${BAD}；评审 Claude · m`);
  assert.equal(card({ running: { task: "T-007", role: "test", agent: "" } }), "");
});

test("同一个模型：任务卡提示；接入填的一样时，只提示在途的任务", () => {
  assert.ok(card(ran({ models, same_model: true }), "done").includes(SAME));
  assert.ok(card({ same_model: true }).includes(SAME));
  assert.equal(card({ same_model: true }, "done"), "");
  const ui = page("#tasks");  // 任务卡上真的有这一行
  ui.renderState({ project_name: "demo", tasks: [task()], agents: [] }, { enabled: true, owner: true, halt: "", runs: 1, daily_runs: 12, max_rounds: 3, ...ran({ models, same_model: true }) });
  assert.ok(ui.text(ui.run(`taskCard(${JSON.stringify(task())})`)).includes(SAME));
});

test("右栏的模型名用接入里填的，没有时看命令", () => {
  const ui = page();
  assert.deepEqual(["{ model: 'coder', command: ['claude', '--model', 'old'] }", "{ model: '', command: ['claude', '--model', 'old'] }", "{ command: ['claude'] }"].map((m) => ui.run(`modelOf(${m})`)),
    ["coder", "old", "默认模型"]);
});
