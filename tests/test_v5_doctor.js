// node --test tests/test_v5_doctor.js
// T-145 设置页「常规」的环境检查：开始、正在检查时每秒读一次、逐项显示、出错、不是总入口。
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { page } = require("./v5_dom");

const IDLE = { running: false, result: null }, RUNNING = { running: true, result: null };
const DONE = { running: false, result: { ok: false, text: "结论：现在还不能用 RelayTern。", at: "2026-12-29T00:00:00+00:00", items: [
  { name: "Windows", state: "通过", text: "版本 10.0.26300" }, { name: "Git 命令", state: "不通过", text: "找不到 <b>git</b>；请安装" },
  { name: "Codex CLI 登录", state: "无法确认", text: "请自己登录" }] } };

async function open(first = IDLE, status = 200, pathname = "/") {
  const ui = page("#settings", undefined, true, undefined, pathname);
  ui.reply(first, status);
  await ui.run("loadDoctor()");
  await ui.flush();
  ui.box = () => ui.run("doctorBox");
  ui.shown = () => ui.text(ui.box());
  ui.button = () => ui.buttons(ui.box())[0];
  ui.sent = () => ui.calls.splice(0).map((c) => c.slice(0, 2).join(" "));
  return ui;
}

test("点「开始检查」以后每秒读一次状态，结束就停，逐项显示结果和处理办法", async () => {
  const ui = await open();
  assert.deepEqual(ui.sent(), ["GET /api/hub/doctor"]);
  assert.match(ui.shown(), /还没有检查过/);
  await ui.elapse(5000);
  assert.deepEqual(ui.sent(), []);  // 没有在检查：不轮询
  ui.reply(RUNNING);
  ui.button().click();
  await ui.flush();
  assert.match(ui.shown(), /正在检查/);
  assert.equal(ui.button().disabled, true);
  ui.reply(RUNNING);
  await ui.elapse(1000);
  ui.reply(DONE);
  await ui.elapse(1000);
  assert.deepEqual(ui.sent(), ["POST /api/hub/doctor", "GET /api/hub/doctor", "GET /api/hub/doctor"]);
  const tags = Array.from(ui.box().querySelectorAll("span")).filter((n) => /^tag/.test(n.className)).map((n) => [n.className, ui.text(n)]);
  assert.deepEqual(tags, [["tag ok", "通过"], ["tag err", "不通过"], ["tag warn", "无法确认"]]);
  for (const s of ["版本 10.0.26300", "找不到 <b>git</b>；请安装", "请自己登录", "结论：现在还不能用 RelayTern。"]) assert.ok(ui.shown().includes(s), s);
  assert.ok(ui.shown().indexOf("结论：") > ui.shown().indexOf("请自己登录"));  // 结论里写的是「见上面这几项」
  assert.equal(ui.button().disabled, false);
  await ui.elapse(5000);
  assert.deepEqual(ui.sent(), []);
});

test("重复点击只发一次；点之前发出、之后才回来的旧状态不算数", async () => {
  const ui = await open(), old = ui.hold();
  ui.run("loadDoctor()");
  const answer = ui.hold();
  ui.button().click();
  await ui.run("loadDoctor(true)");
  await ui.run("loadDoctor()");
  assert.equal(ui.button().disabled, true);
  await old(IDLE);
  assert.match(ui.shown(), /正在检查/);
  await answer(RUNNING);
  assert.deepEqual(ui.sent().filter((c) => c.startsWith("POST")), ["POST /api/hub/doctor"]);
  assert.match(ui.shown(), /正在检查/);
});

test("没开始成写明原因，可以再点；检查途中断开会接着读，离开设置页就不读了", async () => {
  const ui = await open();
  ui.reply({ error: "看板忙" }, 503);
  ui.button().click();
  await ui.flush();
  assert.match(ui.shown(), /没有开始检查：看板忙/);
  assert.equal(ui.button().disabled, false);
  ui.reply(RUNNING);
  ui.button().click();
  await ui.flush();
  ui.reply({ error: "看板忙" }, 503);
  await ui.elapse(1000);
  assert.match(ui.shown(), /读不到环境检查的状态：看板忙/);
  ui.reply(RUNNING);
  await ui.elapse(1000);
  assert.doesNotMatch(ui.shown(), /看板忙/);
  ui.location.hash = "#tasks";
  ui.reply(RUNNING);
  await ui.elapse(1000);
  ui.sent();
  await ui.elapse(5000);
  assert.deepEqual(ui.sent(), []);
});

test("子项目的页面也用总入口的那一份；单独启动的项目看板没有这个检查", async () => {
  const sub = await open(IDLE, 200, "/p/demo-a/");
  assert.deepEqual(sub.sent(), ["GET /api/hub/doctor"]);
  assert.equal(sub.text(sub.button()), "开始检查");
  const alone = await open({ detail: "Not Found" }, 404);
  assert.deepEqual(alone.buttons(alone.box()), []);
  assert.match(alone.shown(), /不是总入口/);
});

test("用专用密钥登录也能点；打开设置页时读一次，不在设置页不读", async () => {
  const ui = await open();
  ui.run('ME = { name: "Jarvis", grants: [] }; renderDoctor()');
  assert.equal(ui.text(ui.button()), "开始检查");
  assert.ok(!ui.button().disabled);
  const chat = { project: "cgm", group: "cgm", groups: [], members: [] };
  const serve = async (url) => ({ status: 200, data: url === "/api/hub/doctor" ? DONE : url === "/api/state" ? { tasks: [], agents: [] }
    : url.startsWith("/api/chat/state") ? chat : {} });
  for (const [hash, times] of [["#settings", 1], ["#tasks", 0]]) {
    const fresh = page(hash, undefined, false);
    await fresh.boot(serve);
    await fresh.message("hello");
    assert.equal(fresh.calls.filter((c) => c[1] === "/api/hub/doctor").length, times, hash);
  }
});
