// node --test tests/test_v5_reply_lang.js
// T-153：设置页的「AI 的回复语言」；英文界面里新建和添加项目时带上 lang；规格写了 Manual check 的任务，专用密钥也要填验收说明。
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { test } = require("node:test");
const { page } = require("./v5_dom");

const EN = JSON.parse(fs.readFileSync(path.join(__dirname, "../nexus/static/en.json"), "utf8"));

function open(more = {}, hash = "#settings") {
  const ui = page(hash);
  ui.run("globalThis.reads = 0; refresh = async () => { reads++; }");
  ui.draw = (add = {}) => ui.renderState({ project_name: "demo", tasks: [], me: null, ...more, ...add }, null, null);
  ui.draw();
  ui.row = () => ui.text(ui.run("replyBox"));
  ui.radios = () => Array.from(ui.run("replyBox").querySelectorAll("button")).filter((b) => b.role === "radio");
  ui.checked = () => ui.radios().map((b) => [b.value, b["aria-checked"]]);
  return ui;
}

test("设置 → 常规里有「AI 的回复语言」，选中的是现在的；后台没给时不显示", () => {
  const ui = open({ reply_lang: "zh" });
  assert.match(ui.row(), /^AI 的回复语言简体中文English这个项目的 AI 写任务说明、评审意见、笔记、提交说明和聊天时用的语言。/);
  assert.match(ui.text(ui.boxes["settings-sections"].children[0]), /^常规.*AI 的回复语言/);
  assert.deepEqual(ui.checked(), [["zh", "true"], ["en", "false"]]);
  ui.draw({ reply_lang: "en" });
  assert.deepEqual(ui.checked(), [["zh", "false"], ["en", "true"]]);
  assert.equal(open().row(), "");
});

test("点另一种就保存并重新读取；点现在这种什么都不发；保存途中再点不重复发", async () => {
  const ui = open({ reply_lang: "zh" });
  ui.calls.length = 0;
  await ui.radios()[0].click();
  assert.deepEqual(ui.calls, []);
  const answer = ui.hold();
  const saved = ui.radios()[1].click();
  ui.radios()[1].click();
  await answer({ reply_lang: "en" });
  await saved;
  await ui.flush();
  assert.deepEqual(ui.calls, [["POST", "/api/reply-lang", { lang: "en" }]]);
  assert.deepEqual(ui.checked(), [["zh", "false"], ["en", "true"]]);
  assert.ok(ui.run("reads") > 0);
});

test("没有保存成时写明原因，仍显示原来的，可以再试", async () => {
  const ui = open({ reply_lang: "zh" });
  ui.run("globalThis.said = []; toast = (s) => said.push(s)");
  ui.reply({ error: "任务库写不了" }, 400);
  await ui.radios()[1].click();
  await ui.flush();
  assert.deepEqual(Array.from(ui.run("said")), ["没有保存：任务库写不了"]);
  assert.deepEqual(ui.checked(), [["zh", "true"], ["en", "false"]]);
  ui.reply({ reply_lang: "en" });
  await ui.radios()[1].click();
  await ui.flush();
  assert.deepEqual(ui.checked(), [["zh", "false"], ["en", "true"]]);
});

test("专用密钥只能看现在是哪种，改要请本人；「去处理」打开设置页", async () => {
  const ui = open({ reply_lang: "en", me: { name: "Jarvis", grants: ["project"] } });
  assert.deepEqual(ui.radios().map((b) => [b.value, b["aria-checked"], b.disabled]), [["zh", "false", true], ["en", "true", true]]);
  const button = Array.from(ui.run("replyBox").querySelectorAll("button")).find((b) => b.role !== "radio");
  assert.match(ui.text(button), /请本人处理/);
  ui.calls.length = 0;
  ui.reply({});
  await button.click();
  await ui.flush();
  assert.deepEqual(ui.calls[0], ["POST", "/api/asks", { action: "language", task: null }]);
  assert.equal(ui.run('askPlace("language")'), "#settings");
});

test("英文界面里新建和添加项目带上 lang；中文界面的请求和以前一样", async () => {
  const ui = open({}, "#projects");
  assert.equal(ui.run("JSON.stringify(uiLang())"), "{}");
  ui.reply(EN);
  await ui.run('setLang("en", true)');
  assert.equal(ui.run("JSON.stringify(uiLang())"), '{"lang":"en"}');
  await ui.run('setLang("zh", true)');
  assert.equal(ui.run("JSON.stringify(uiLang())"), "{}");
  const source = fs.readFileSync(path.join(__dirname, "../nexus/static/v5.html"), "utf8");
  for (const url of ["/api/hub/create", "/api/hub/attach"]) assert.match(source, new RegExp(`api\\("${url}", \\{ [^}]*\\.\\.\\.uiLang\\(\\) \\}\\)`));
});

test("规格里写了 Manual check 和写了「人工验收」一样，专用密钥要代做验收；本人不用", () => {
  const ui = page();
  const needs = (spec, me) => {
    const task = { key: "T-007", id: 7, title: "t", spec, status: "approve", owner: null, implementers: "claude" };
    ui.renderState({ project_name: "demo", tasks: [task], in_flight: task, me }, null, null);
    return ui.run("needsAccept(S.tasks[0])");
  };
  const key = { name: "Jarvis", grants: [] };
  for (const [spec, want] of [["人工验收：看", true], ["Manual check: look", true], ["manual  CHECK", true], ["Read the manual, then check", false], ["", false], [null, false]]) {
    assert.equal(needs(spec, key), want, String(spec));
    assert.equal(needs(spec, null), false);
  }
});
