// 审查页的画面对比（T-089）：有前后图、只有改动后、完全相同、没有截图，以及放大和前后切换。
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { page, html } = require("./v5_dom");

const diff = { key: "T-007", title: "t", implementers: "codex", reviewer: "claude", summary: "", message: "m", problems: [], version: "v",
  files: [{ path: "a.js", status: "修改", added: 1, removed: 0 }] };
const find = (node, tag) => typeof node === "string" ? [] : (node.tagName === tag ? [node] : []).concat(Array.from(node.children).flatMap((n) => find(n, tag)));

function toggle(node, open = true) { node.open = open; node.ontoggle(); }  // 点标题展开或收起
async function enter(data, { status = 200, pathname, expand = true } = {}) {
  const ui = page("", undefined, true, undefined, pathname);
  ui.shots.reply = { data, status };
  ui.reply(diff);
  ui.reply({ lines: [] });
  ui.navigate("#review/T-007");
  await ui.flush();
  const list = ui.boxes["shots-list"];
  assert.ok(!ui.boxes["review-shots"].open);  // 默认收起，摘要写在标题行
  if (expand) toggle(ui.boxes["review-shots"]);
  return { ui, b: ui.boxes, list, items: () => find(list, "DETAILS"), summary: () => ui.text(ui.boxes["shots-summary"]) };
}
const srcs = (node) => find(node, "IMG").map((img) => img.src);
const url = (task, name) => `/api/tasks/${task}/shots/${name}`;

test("有前后图：左边改动前、右边改动后，写明改动前是哪个任务，点击放大", async () => {
  const { ui, b, list, items, summary } = await enter({ before: "T-006", note: "", shots: [{ name: "workbench-light-2560.png", status: "changed" }] });
  assert.ok(!b["review-shots"].hidden);
  assert.equal(summary(), "画面对比 · 1 个有变化");
  assert.match(ui.text(list), /截图只供参考，不影响能不能提交。改动前是 T-006 完成时的画面/);
  const [item] = items();
  assert.ok(item.open);
  assert.equal(ui.text(find(item, "SUMMARY")[0]), "工作台 · 浅色主题 · 2560 宽有变化");
  assert.deepEqual(srcs(item), [url("T-006", "workbench-light-2560.png"), url("T-007", "workbench-light-2560.png")]);
  assert.deepEqual(find(item, "IMG").map((img) => img.alt.split(" ").at(-1)), ["改动前（T-006）", "改动后（T-007）"]);
  // 放大：从点的那张开始，同一位置切换
  ui.buttons(item)[1].click();
  const [before, after] = find(b["shot-images"], "IMG"), dialog = b["shot-dialog"], side = () => ui.text(b["shot-side"]);
  assert.ok(dialog.open && before.hidden && !after.hidden && !b["shot-switch"].hidden);
  assert.deepEqual([side(), ui.text(b["shot-switch"])], ["改动后（T-007）", "切换到改动前"]);
  b["shot-switch"].click();
  assert.ok(!before.hidden && after.hidden);
  assert.deepEqual([side(), ui.text(b["shot-switch"])], ["改动前（T-006）", "切换到改动后"]);
  const calls = ui.calls.length;
  ui.run('window.onkeydown({key:"j",target:{tagName:"DIV"},preventDefault(){}})');  // 放大时 J/K 不翻文件
  assert.equal(ui.calls.length, calls);
  b["shot-close"].click();
  assert.ok(!dialog.open);
  ui.buttons(item)[0].click();
  assert.equal(side(), "改动前（T-006）");
  ui.navigate("#tasks");
  assert.ok(!dialog.open);
});

test("只有改动后：没有旧图可比时只显示一张，放大时没有切换按钮", async () => {
  const { ui, b, list, items, summary } = await enter({ before: null, note: "", shots: [{ name: "git-1280.png", status: "new" }] });
  assert.equal(summary(), "画面对比 · 1 个没有旧图");
  assert.match(ui.text(list), /还没有已完成的任务留下截图，只显示改动后/);
  const [item] = items();
  assert.ok(item.open);
  assert.match(ui.text(item), /Git · 1280 宽没有旧图，只有改动后/);
  assert.deepEqual(srcs(item), [url("T-007", "git-1280.png")]);
  ui.buttons(item)[0].click();
  assert.ok(b["shot-dialog"].open && b["shot-switch"].hidden);
  assert.equal(ui.text(b["shot-side"]), "改动后（T-007）");
});

test("完全相同的画面收起、写「没有变化」，排在有变化的后面；没收的图写明", async () => {
  const { ui, list, items, summary } = await enter({ before: "T-006", note: "有 1 个新文件没有收：x.png", shots: [
    { name: "git-1280.png", status: "same" }, { name: "review-1280.png", status: "new" }, { name: "tasks-1280.png", status: "changed" }] });
  assert.equal(summary(), "画面对比 · 1 个有变化，1 个没有旧图，1 个没有变化");
  assert.deepEqual(items().map((n) => [ui.text(find(n, "SUMMARY")[0]), !!n.open]),
    [["任务 · 1280 宽有变化", true], ["审查 · 1280 宽没有旧图，只有改动后", true], ["Git · 1280 宽没有变化", false]]);
  assert.match(ui.text(list), /有 1 个新文件没有收：x\.png/);
});

test("图片展开了才下载：整块收起时一张都不读，没有变化的画面点开才读", async () => {
  const { b, items } = await enter({ before: "T-006", note: "", shots: [{ name: "git-1280.png", status: "same" }, { name: "tasks-1280.png", status: "changed" }] }, { expand: false });
  const [changed, same] = items(), loaded = (node) => srcs(node).filter(Boolean).length;
  assert.deepEqual([loaded(changed), loaded(same)], [0, 0]);
  toggle(b["review-shots"]);
  assert.deepEqual([loaded(changed), loaded(same)], [2, 0]);
  toggle(same);
  assert.deepEqual(srcs(same), [url("T-006", "git-1280.png"), url("T-007", "git-1280.png")]);
});

test("没有截图：不用展开就看得到原因；读取失败也写明，都不影响审查和提交", async () => {
  for (const [data, options, text] of [
    [{ before: null, shots: [], note: "这次没有改页面（nexus/static/）" }, {}, "没有截图：这次没有改页面（nexus/static/）"],
    [{ before: null, shots: [], note: "全量测试还没有通过，通过后才有截图" }, {}, "没有截图：全量测试还没有通过，通过后才有截图"],
    [{ detail: "任务库忙" }, { status: 500 }, "没有截图：读取截图失败：任务库忙"],
  ]) {
    const { b, list, items, summary, ui } = await enter(data, options);
    assert.equal(summary(), "画面对比 · " + text);
    assert.equal(items().length, 0);
    assert.match(ui.text(list), /截图只供参考，不影响能不能提交/);
    find(b["review-files"], "INPUT")[0].check();
    assert.ok(!b["review-commit"].disabled);
  }
});

test("打开页面以后全量测试才通过：自动重新读取，结果没换时不重复读", async () => {
  const { ui, summary } = await enter({ before: null, shots: [], note: "全量测试还没有通过，通过后才有截图" });
  assert.deepEqual(ui.shots.calls, ["/api/tasks/7/shots"]);
  ui.shots.reply = { data: { before: null, note: "", shots: [{ name: "git-1280.png", status: "new" }] }, status: 200 };
  const passed = { owner: true, tasks: {}, tests: { "T-007": { at: "2026-01-01T00:00:00Z", seconds: 1, passed: 1 } } };
  for (let i = 0; i < 2; i++) { ui.show("approve", passed); await ui.flush(); }
  assert.equal(ui.shots.calls.length, 2);
  assert.equal(summary(), "画面对比 · 1 个没有旧图");
});

test("子项目页面里图片地址带项目前缀；离开后忽略过期的结果", async () => {
  const { list } = await enter({ before: null, note: "", shots: [{ name: "git-1280.png", status: "new" }] }, { pathname: "/p/shop/" });
  assert.deepEqual(srcs(list), ["/p/shop" + url("T-007", "git-1280.png")]);
  const ui = page();
  let done;
  ui.shots.reply = new Promise((resolve) => { done = resolve; });
  ui.reply(diff);
  ui.reply({ lines: [] });
  ui.navigate("#review/T-007");
  await ui.flush();
  ui.navigate("#");
  done({ data: { before: null, note: "", shots: [{ name: "git-1280.png", status: "new" }] }, status: 200 });
  await ui.flush();
  assert.equal(find(ui.boxes["shots-list"], "IMG").length, 0);
  assert.ok(ui.boxes["review-shots"].hidden);
});

test("画面对比在文件列表上方，可以折叠", () => {
  assert.match(html, /<details id="review-shots" hidden><summary[\s\S]*<div class="review-body" id="review-body">/);
});
