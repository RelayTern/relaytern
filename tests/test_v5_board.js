// node --test tests/test_v5_board.js
// T-103 重启和关闭看板：设置页「常规」的两个按钮、确认框、断开后重连、已关闭。
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { page } = require("./v5_dom");

const hub = (more = {}) => ({ hub: { name: "cgm", path: "F:\\CGM" }, error: "", launched: true, boot: "a1", projects: [
  { name: "demo-a", path: "F:\\demo-a", status: "running", label: "运行中", reason: "" },
  { name: "broken", path: "F:\\broken", status: "stopped", label: "已停止", reason: "", log: [] },
  { name: "shop", path: "F:\\shop", status: "running", label: "运行中", reason: "" }], ...more });
const auto = (running = null) => ({ tasks: {}, running });
const job = (task, role, agent) => auto({ task, role, agent, round: 1, since: "2026-12-26T00:00:00+00:00" });

async function open(data = hub(), pathname = "/") {
  const ui = page("#settings", undefined, true, undefined, pathname);
  ui.reloads = 0;
  ui.location.reload = () => { ui.reloads++; };
  ui.reply(data);
  await ui.run("loadHub()");
  await ui.flush();
  ui.calls.length = 0;
  ui.board = () => ui.buttons(ui.run("generalBox").parentNode).map(ui.text);
  ui.press = async (label) => { ui.buttons(ui.run("generalBox").parentNode).find((b) => ui.text(b) === label).click(); await ui.flush(); };
  ui.body = () => ui.text(ui.boxes["board-body"]);
  ui.title = () => ui.text(ui.boxes["board-title"]);
  ui.fail = async (ms) => {  // 过 ms 毫秒，这期间连不上：没有 HTTP 状态
    ui.run('realFetch = fetch; fetch = async () => { throw new TypeError("Failed to fetch"); }');
    await ui.elapse(ms);
    ui.run("fetch = realFetch");
  };
  ui.confirm = async (kind, states = [auto(), auto(), auto()]) => {  // 打开确认框并读完各项目的状态
    ui.reply(hub());
    for (const s of states) ui.reply(s);
    await ui.press(kind);
  };
  return ui;
}

test("两个按钮只在由 launch.py 启动的总入口上显示", async () => {
  assert.deepEqual((await open()).board(), ["重启看板", "关闭看板"]);
  assert.deepEqual((await open(hub({ launched: false }))).board(), []);  // 用 --console 开着的
  assert.deepEqual((await open(hub(), "/p/demo-a/")).board(), []);  // 子项目页面
  const ui = page("#settings");
  ui.reply({ detail: "没有" }, 404);
  await ui.run("loadHub()");
  assert.deepEqual(ui.buttons(ui.run("generalBox").parentNode), []);  // 不是总入口
});

test("确认框：列出所有项目正在运行的任务和测试，写明会中断、重启后要点「释放并继续」；读完才能确认，默认焦点在取消", async () => {
  const ui = await open(), answer = ui.hold();
  for (const s of [job("T-007", "implement", "claude"), job("T-012", "test", "nexus"), job("体检", "check", "nexus")]) ui.reply(s);
  await ui.press("重启看板");
  assert.equal(ui.topDialog(), "board-dialog");
  assert.equal(ui.title(), "重启看板？");
  assert.match(ui.body(), /正在读取/);
  assert.equal(ui.boxes["board-ok"].disabled, true);
  assert.equal(ui.focused().id, "board-cancel");
  await answer(hub());
  assert.deepEqual(ui.calls.map((c) => c.slice(0, 2)), [["GET", "/api/hub/projects"], ["GET", "/api/auto/state"],
    ["GET", "/p/demo-a/api/auto/state"], ["GET", "/p/shop/api/auto/state"]]);
  for (const s of ["cgm · T-007 实现（Claude）", "demo-a · T-012 全量测试", "shop · 体检", "重启会中断正在运行的任务和测试", "重启后要点「释放并继续」"])
    assert.ok(ui.body().includes(s), s);
  assert.equal(ui.text(ui.boxes["board-ok"]), "确认重启");
  assert.equal(ui.boxes["board-ok"].disabled, false);
  ui.boxes["board-cancel"].click();
  assert.equal(ui.boxes["board-dialog"].open, false);
  assert.ok(!ui.calls.some((c) => c[0] === "POST"));  // 取消：什么都不发
  await ui.confirm("关闭看板", [auto(), job("T-001", "review", "codex"), auto()]);
  assert.equal(ui.title(), "关闭看板？");
  assert.ok(ui.body().includes("demo-a · T-001 评审（Codex）") && ui.body().includes("再次启动后要点「释放并继续」"));
  ui.boxes["board-dialog"].escape();
  assert.equal(ui.run("leaving"), null);
});

test("确认框：没有正在运行的写明没有；读不到的项目照实列出，仍然可以确认；名称按文本显示", async () => {
  const ui = await open();
  await ui.confirm("重启看板");
  assert.match(ui.body(), /所有项目都没有正在运行的任务和测试/);
  ui.boxes["board-cancel"].click();
  ui.reply(hub());
  ui.reply(auto());
  ui.reply({ error: "<b>后台没有响应</b>" }, 502);
  ui.reply(auto());
  await ui.press("重启看板");
  assert.ok(ui.body().includes("读不到这些项目") && ui.body().includes("demo-a：<b>后台没有响应</b>"));
  assert.doesNotMatch(ui.body(), /都没有正在运行/);
  assert.equal(ui.boxes["board-ok"].disabled, false);
});

test("重启：断开期间一直重试，换了进程才刷新本页，不打开新标签页", async () => {
  const ui = await open();
  await ui.confirm("重启看板");
  ui.calls.length = 0;
  ui.reply({ boot: "a1" });
  ui.reply(hub());  // 旧的看板还没退出
  ui.boxes["board-ok"].click();
  await ui.flush();
  assert.deepEqual(ui.calls.map((c) => c.slice(0, 2)), [["POST", "/api/hub/restart"], ["GET", "/api/hub/projects"]]);
  assert.equal(ui.title(), "正在重启看板…");
  assert.equal(ui.boxes["board-actions"].hidden, true);
  assert.equal(ui.reloads, 0);
  ui.boxes["board-dialog"].escape();  // 关不掉
  ui.boxes["board-dialog"].close();
  assert.equal(ui.topDialog(), "board-dialog");
  for (let i = 0; i < 60; i++) await ui.fail(1000);  // 断开
  ui.reply({});  // 回应只收到一半：不算新的看板
  await ui.elapse(1000);
  assert.equal(ui.reloads, 0);
  assert.equal(ui.title(), "正在重启看板…");
  assert.match(ui.body(), /提示框.*F:\\CGM\\start-nexus\.bat/);
  ui.reply(hub({ boot: "b2" }));  // 新的看板
  await ui.elapse(1000);
  assert.equal(ui.reloads, 1);
  assert.equal(ui.location.hash, "#settings");
  ui.calls.length = 0;
  await ui.elapse(5000);
  assert.ok(!ui.calls.some((c) => c[1] === "/api/hub/projects"));  // 刷新以后不再问
});

test("关闭：连不上以后写明看板已关闭和怎么再启动，不再重连事件流；再次启动后刷新本页", async () => {
  const ui = await open();
  ui.run("connect()");
  await ui.confirm("关闭看板");
  ui.reply({ boot: "a1" });
  ui.reply({ error: "忙" }, 503);  // 还有程序在回应：不算关闭
  ui.boxes["board-ok"].click();
  await ui.flush();
  assert.deepEqual(ui.calls.filter((c) => c[0] === "POST").map((c) => c[1]), ["/api/hub/stop"]);
  assert.equal(ui.title(), "正在关闭看板…");
  await ui.fail(1000);
  assert.equal(ui.title(), "看板已关闭");
  assert.match(ui.body(), /再次启动：双击 F:\\CGM\\start-nexus\.bat/);
  assert.match(ui.text(ui.boxes["pill-conn"]), /看板已关闭/);
  assert.equal(ui.live(), 0);
  assert.equal(ui.topDialog(), "board-dialog");
  ui.run("connect()");
  assert.equal(ui.live(), 0);
  ui.reply(hub({ boot: "b2" }));
  await ui.elapse(5000);
  assert.equal(ui.reloads, 1);
});

test("请求被拒绝时确认框不关、写明原因，可以再试；没确认完之前不能重复点", async () => {
  const ui = await open();
  await ui.confirm("重启看板");
  ui.calls.length = 0;
  const answer = ui.hold();
  ui.boxes["board-ok"].click();
  ui.boxes["board-ok"].click();
  await ui.flush();
  assert.equal(ui.calls.length, 1);
  assert.equal(ui.boxes["board-cancel"].disabled, true);
  await answer({ error: "这个看板不是由 launch.py 在后台启动的" }, 409);
  assert.equal(ui.text(ui.boxes["board-error"]), "重启失败：这个看板不是由 launch.py 在后台启动的");
  assert.ok(ui.boxes["board-dialog"].open && !ui.boxes["board-ok"].disabled && !ui.boxes["board-cancel"].disabled);
  assert.equal(ui.title(), "重启看板？");
  ui.boxes["board-cancel"].click();
  assert.equal(ui.run("leaving"), null);
});
