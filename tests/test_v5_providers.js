// node --test tests/test_v5_providers.js
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { page } = require("./v5_dom");

function elements(node) {
  return typeof node === "string" ? [] : [node, ...Array.from(node.children).flatMap(elements)];
}

const state = { project_name: "demo", tasks: [], agents: [
  { name: "agy", limited_until: "2000-01-01T00:00:00Z" },
  { name: "codex", limited_until: "2099-01-01T00:00:00Z" },
  { name: "claude" },
] };

function providers() {
  const writes = [];
  const ui = page("#settings", {
    getItem: () => null, setItem: (...args) => writes.push(args),
    removeItem: key => writes.push(key), clear: () => writes.push("clear"),
  });
  ui.renderState(state);
  const card = ui.boxes["settings-sections"].children.find(c => ui.text(c).startsWith("模型与供应商"));
  const rows = () => elements(card).filter(n => n.className === "quota-item");
  const button = (row, label) => ui.buttons(row).find(b => ui.text(b) === label);
  return { ...ui, card, rows, button, writes };
}

test("已接入行跟随 agents 的顺序和限流状态，按成员 key 读取 CLI 模型", async () => {
  const { card, rows, text, reply, loadChat, renderState } = providers();
  assert.ok(text(card).includes("RelayTern 只启动你自己安装、自己登录的官方命令行工具，不读取也不保存登录凭据。用量算在你自己的账号上，以各家条款为准。本项目和 Anthropic、OpenAI、Google 没有关联。"));
  assert.deepEqual(elements(card).filter(n => n.tagName === "H3").map(text), ["已接入", "API 接入", "预留（未接入）"]);
  reply({ group: "demo", groups: [], members: [
    { key: "claude", command: ["cli", "--model=claude-test"] },
    { key: "agy", command: ["cli"] },
    { key: "codex", command: ["cli", "-m", "codex-test"] },
  ] });
  await loadChat("");
  const expected = [
    ["Google · Antigravity (agy)", "默认模型", "正常"],
    ["OpenAI · Codex CLI", "codex-test", "限流至 "],
    ["Anthropic · Claude Code", "claude-test", "正常"],
  ];
  assert.equal(rows().length, expected.length);
  rows().forEach((row, i) => {
    for (const value of [...expected[i], "会员登录 · 官方客户端"]) assert.ok(text(row).includes(value), value);
    assert.equal(text(elements(row).find(n => n.className === "av")), expected[i][0][0]);
  });
  renderState({ ...state, agents: [{ name: "codex" }] });
  assert.equal(rows().length, 1);
  assert.match(text(rows()[0]), /OpenAI · Codex CLI.*codex-test.*正常/);
});

test("在对应的已接入行填写限流时间和备注，仍提交到该 agent 原接口", async () => {
  const { rows, button, calls, reply, refreshes } = providers();
  const row = rows()[2];
  button(row, "标记限流").click();
  const inputs = elements(row).filter(n => n.tagName === "INPUT");
  const values = { limited_until: "2099-05-06T10:00:00+08:00", memo: "稍后恢复" };
  for (const input of inputs) input.value = values[input.name];
  reply();
  await button(row, "保存").click();
  assert.deepEqual(calls, [["POST", "/api/agents/claude", values]]);
  assert.equal(refreshes(), 1);
  assert.equal(button(row, "标记限流")["aria-expanded"], "false");
});

test("六个预留行只展开说明，整个分组除原限流编辑器和「用什么调用」外没有输入控件，不请求或写存储", async () => {
  const { card, text, calls, writes, refreshes } = providers();
  const names = ["DeepSeek", "通义千问 Qwen", "Kimi", "智谱 GLM", "Ollama（本地）", "自定义（兼容 OpenAI 接口）"];
  const info = "将来接入时需要：接口协议、地址、模型 ID、密钥、允许的能力（仅对话 / 只读评审 / 受控研发）、每日费用上限。密钥存放方式和费用规则到第二阶段再定，现在不保存任何配置、不发请求。";
  const reserved = elements(card).filter(n => n.className === "provider-placeholder");
  assert.equal(reserved.length, names.length);
  for (const [i, row] of reserved.entries()) {
    const [toggle, description] = row.children;
    assert.ok(text(toggle).includes(names[i]));
    assert.equal(text(toggle.children.at(-1)), "未接入");
    assert.equal(toggle["aria-controls"], description.id);
    assert.equal(toggle["aria-expanded"], "false");
    assert.ok(description.hidden);
    await toggle.click();
    assert.equal(toggle["aria-expanded"], "true");
    assert.equal(description.hidden, false);
    assert.equal(text(description), info);
    assert.equal(elements(description).length, 1);
  }
  const uses = elements(card).filter(n => n.tagName === "SELECT");  // 只有 Codex 和 Claude 能选（T-142，test_v5_spend.js）
  assert.deepEqual(uses.map(n => n.getAttribute("aria-label")), ["Codex 用什么调用", "Claude 用什么调用"]);
  const controls = elements(card).filter(n => !uses.includes(n) && (["INPUT", "TEXTAREA", "SELECT"].includes(n.tagName) ||
    n.getAttribute("contenteditable") != null || n.contentEditable === "true"));
  const editors = elements(card).filter(n => n.className === "quota-edit");
  assert.equal(editors.length, 3);
  assert.deepEqual(controls, editors.flatMap(editor => elements(editor).filter(n => n.tagName === "INPUT")));
  assert.deepEqual(controls.map(n => n.name), state.agents.flatMap(() => ["limited_until", "memo"]));
  for (const row of reserved) {
    await row.children[0].click();
    assert.ok(row.children[1].hidden);
  }
  assert.deepEqual(calls, []);
  assert.deepEqual(writes, []);
  assert.equal(refreshes(), 0);
});

test("原来不能点的「添加供应商」换成能点的「添加 API 接入」（对照表 E24，表单见 test_v5_api.js）", () => {
  const { card, text, button } = providers();
  assert.ok(!button(card, "添加 API 接入").disabled);
  assert.doesNotMatch(text(card), /添加供应商/);
});
