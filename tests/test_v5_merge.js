// node --test tests/test_v5_merge.js
// T-106：有任务目录的任务在确认框里显示提交、合并到哪一步，完成后没清掉的可以重试清理。
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { page } = require("./v5_dom");

const preview = { message: "说明", task_md: true, files: [{ path: "x.js", status: "修改" }], problems: [], tests: null,
  committed: false, merge: { target: "main", problems: [] } };
const done = { commit: "abcdef1", merge: "1234567", task: { status: "done" }, clean: { status: "已清理", reason: null } };

test("第一次点：写明会合并到哪里；暂时不能合并的原因只提醒，不挡提交", async () => {
  const ui = page(), b = ui.boxes;
  ui.reply({ ...preview, merge: { target: "main", problems: ["主目录有未提交的改动：a.txt"] } });
  await ui.click("提交并完成");
  assert.match(b["commit-merge"].textContent, /提交到任务分支，再合并到 main/);
  assert.match(b["commit-blockers"].textContent, /可以先提交.*\n· 主目录有未提交的改动：a\.txt/);
  assert.ok(b["commit-ok"].disabled && !b["commit-msg"].hidden && !b["commit-tests-row"].hidden);
  b["commit-tests"].check();
  assert.ok(!b["commit-ok"].disabled);
  ui.reply(done);
  await b["commit-ok"].click();
  assert.equal(b.toast.textContent, "T-007 已合并到 main 并完成");
});

test("已经提交过：不再要提交说明和测试确认，直接接着合并；没清掉时写明原因", async () => {
  const ui = page(), b = ui.boxes;
  ui.reply({ ...preview, committed: true, message: "" });
  await ui.click("提交并完成");
  assert.match(b["commit-merge"].textContent, /已经提交到任务分支.*不会重复提交/);
  assert.ok(b["commit-msg"].hidden && b["commit-msg-label"].hidden && b["commit-tests-row"].hidden && !b["commit-ok"].disabled);
  ui.reply({ ...done, clean: { status: "待清理", reason: "被占用" } });
  await b["commit-ok"].click();
  assert.deepEqual(ui.calls.at(-1).slice(0, 2), ["POST", "/api/tasks/7/commit"]);
  assert.match(b.toast.textContent, /已合并到 main 并完成；任务目录待清理：被占用/);
});

test("没有任务目录的任务，确认框和以前一样", async () => {
  const ui = page(), b = ui.boxes, { committed, merge, ...plain } = preview;
  ui.reply({ ...preview, committed: true });  // 先打开过一次别的，状态不能留下来
  await ui.click("提交并完成");
  b["commit-dialog"].escape();
  ui.reply(plain);
  await ui.click("提交并完成");
  assert.equal(b["commit-merge"].textContent + b["commit-blockers"].textContent, "");
  assert.ok(!b["commit-msg"].hidden && !b["commit-msg-label"].hidden && !b["commit-tests-row"].hidden && b["commit-ok"].disabled);
});

test("任务卡写明做到哪一步；已完成、待清理的有「重试清理」", async () => {
  const ui = page("#tasks"), card = () => ui.boxes["task-groups"].textContent;
  const show = (status, merge) => ui.renderState({ project_name: "cgm", in_flight: null, tasks: [{ ...ui.task, status, merge }] }, null, ui.push);
  show("approve", { step: "committed", text: "已提交到任务分支 task/T-007，还没有合并到 main" });
  assert.match(card(), /还没有合并到 main。再点一次「提交并完成」接着做/);
  assert.doesNotMatch(card(), /重试清理/);
  show("done", undefined);
  assert.doesNotMatch(card(), /清理/);
  show("done", { step: "clean", text: "已完成，待清理：任务目录 X" });
  assert.match(card(), /待清理：任务目录 X/);
  const button = () => ui.buttons(ui.boxes["task-groups"]).find((b) => ui.text(b) === "重试清理");
  ui.reply({ status: "待清理", reason: "还被占用" });
  await button().click();
  assert.deepEqual(ui.calls.at(-1), ["POST", "/api/tasks/7/clean", {}]);
  assert.match(ui.boxes.toast.textContent, /还是清理不了：还被占用/);
  ui.reply({ status: "已清理", reason: null });
  await button().click();
  assert.match(ui.boxes.toast.textContent, /任务目录和分支已清理/);
});
