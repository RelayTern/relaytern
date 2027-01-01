// node --test tests/test_v5_checks.js
// T-068：任务卡片上的全量测试结果和按钮、提交确认框里的结果。
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { html, page } = require("./v5_dom");

const passed = { passed: 1234, failed: 0, seconds: 312.4, stale: false };
const auto = (tests, more = {}) => ({ owner: true, enabled: true, tasks: {}, max_rounds: 3, tests, ...more });
const commit = { message: "说明", task_md: false, files: [{ path: "x.js", status: "修改" }], problems: [] };
const labels = (ui) => ui.buttons().map(ui.text);

test("卡片显示通过数量和用时；没通过、已作废和运行中各有说明", () => {
  const ui = page("#tasks"), card = () => ui.boxes["task-groups"].textContent;
  ui.show("approve", auto({ "T-007": passed }));
  assert.match(card(), /全量测试通过：1234 个通过 · 用时 5 分 12 秒/);
  assert.match(ui.boxes.task.textContent, /全量测试通过：1234 个通过/);
  ui.show("approve", auto({ "T-007": { ...passed, passed: null, seconds: 9 } }));
  assert.match(card(), /全量测试通过 · 用时 9 秒/);
  ui.show("approve", auto({ "T-007": { ...passed, stale: true } }));
  assert.match(card(), /已作废/);
  assert.doesNotMatch(card(), /1234 个通过/);
  ui.show("approve", auto({ "T-007": null }));
  assert.match(card(), /全量测试还没有通过/);
  ui.show("approve", auto({ "T-007": null }, { running: { task: "T-007", role: "test", agent: "nexus", since: new Date().toISOString() } }));
  assert.match(card(), /全量测试运行中/);
  for (const tests of [undefined, {}]) {  // 没有配置 [tests]：什么都不显示
    ui.show("approve", auto(tests));
    assert.doesNotMatch(card(), /全量测试/);
  }
});

test("命令带 -m 筛选时写明筛选条件，不写「全量测试通过」；没有筛选的照旧（T-120）", async () => {
  const python = ".venv/Scripts/python.exe", full = "全量测试通过", slow = "测试通过（筛选：not slow）";
  const ui = page("#tasks"), b = ui.boxes, card = () => b["task-groups"].textContent;
  for (const [command, words] of [
    [[python, "-m", "pytest", "-q", "-n", "8", "-m", "not slow"], slow], [["pytest", "-m", "not slow"], slow],
    [["C:\\py\\Scripts\\pytest.exe", "-mnot slow"], slow], [["uv", "run", "pytest", "-m=not slow"], slow],
    [[python, "-m", "pytest", "-m", "slow", "-m", "not slow"], slow],  // pytest 以最后一次为准
    [[python, "run_tests.py", "-m", "not slow"], slow], [[python, "-m", "mytests", "-m", "not slow"], slow],
    [[python, "-m", "pytest", "-q"], full], [["pytest", "--maxfail=1"], full], [[python, "-m", "pytest", "-m", ""], full],
    [[python, "-m", "mytests"], full], [[python, "run_tests.py"], full]]) {
    ui.show("approve", auto({ "T-007": { ...passed, command } }));
    assert.ok(card().includes(`${words}：1234 个通过 · 用时 5 分 12 秒`), command.join(" "));
    assert.equal(card().includes(full), words === full, command.join(" "));
  }
  ui.show("approve", auto({ "T-007": passed }));
  ui.reply({ ...commit, tests: { ...passed, command: ["pytest", "-m", "not slow"] } });  // 提交确认框也一样
  await ui.click("提交并完成");
  assert.match(b["commit-result"].textContent, /^测试通过（筛选：not slow）：1234 个通过.*与评审清单一致/);
});

const run = (where, more) => ({ where, command: ["pytest"], state: "pass", code: 0, passed: 3, failed: 0, skipped: 0, seconds: 1, reason: "", ...more });
for (const [label, r, why, counts] of [
  ["已隔离", { sandbox: true, read: [], outside: [], runs: [run("inside", { passed: 1234, skipped: 2 })] }, /都在沙箱里运行/, "沙箱里：1234 个通过，2 个跳过"],
  ["部分在沙箱外", { sandbox: true, read: [], outside: ["pytest", "-m", "<b>x"], runs: [run("inside"), run("outside", { passed: null })] },
    /在沙箱外运行的命令，它以你的用户权限运行：pytest -m <b>x/, "沙箱里：3 个通过；沙箱外：数量未知"],
  ["没有隔离", {}, /没有写 sandbox = true，测试以你的用户权限直接运行/, null]]) {
  test(`卡片写明测试有没有隔离和原因：${label}（T-122）`, () => {
    const ui = page("#tasks");
    ui.show("approve", auto({ "T-007": { ...passed, ...r } }));
    const card = ui.boxes["task-groups"].textContent;
    assert.match(card, why);
    for (const other of ["已隔离", "部分在沙箱外", "没有隔离"]) assert.equal(card.includes(other), other === label, other);
    if (counts) assert.ok(card.includes(counts), card);
    else assert.doesNotMatch(card, /沙箱里：/);
  });
}

test("按钮只在能运行时出现，开关关着也能用，失败显示原因", async () => {
  const ui = page(), run = "运行全量测试";
  ui.show("approve", auto({ "T-007": null }, { enabled: false }));
  assert.ok(labels(ui).includes(run));
  ui.reply({ error: "正在运行" }, 400);
  await ui.click(run);
  assert.match(ui.boxes["task-error"].textContent, /全量测试没有开始/);
  ui.reply();
  await ui.click(run);
  assert.deepEqual(ui.calls.at(-1), ["POST", "/api/auto/tasks/T-007/test", {}]);
  assert.match(ui.boxes.toast.textContent, /已开始全量测试/);
  for (const [status, a] of [["approve", auto({})], ["approve", auto({ "T-007": null }, { owner: false })], ["review", auto({})],
    ["approve", auto({ "T-007": null }, { running: { task: "T-007", role: "test", since: "" } })], ["approve", null]]) {
    ui.show(status, a);
    assert.ok(!labels(ui).includes(run));
  }
});

test("有一致的测试结果时不用勾选；没有结果时仍要勾选", async () => {
  const ui = page(), b = ui.boxes;
  ui.reply({ ...commit, tests: passed });
  await ui.click("提交并完成");
  assert.match(b["commit-result"].textContent, /1234 个通过.*与评审清单一致/);
  assert.ok(b["commit-tests-row"].hidden && !b["commit-result"].hidden && !b["commit-ok"].disabled);
  ui.reply({ commit: "abcdef123" });
  await b["commit-ok"].click();
  assert.deepEqual(ui.calls.at(-1), ["POST", "/api/tasks/7/commit", { message: "说明", tests_confirmed: false }]);
  ui.show();
  ui.reply({ ...commit, tests: null });
  await ui.click("提交并完成");
  assert.ok(!b["commit-tests-row"].hidden && b["commit-result"].hidden && b["commit-ok"].disabled);
  b["commit-tests"].check();
  assert.ok(!b["commit-ok"].disabled);
  b["commit-dialog"].escape();
  ui.reply({ ...commit, tests: passed, problems: ["暂存区有内容"] });
  await ui.click("提交并完成");
  assert.ok(b["commit-ok"].disabled);  // 其他检查不通过时照样不能提交
});

const running = { task: "T-007", role: "test", agent: "nexus", since: new Date().toISOString() };
const finishButtons = (ui, node) => ui.buttons(node).filter((b) => ["提交并完成", "完成"].includes(ui.text(b)));
const blockedCases = [
  [auto({ "T-007": null }, { running }), /全量测试运行中/],
  [auto({ "T-007": passed }, { running }), /全量测试运行中/],
  [auto({ "T-007": null }), /还没有通过/],
  [auto({ "T-007": { ...passed, stale: true } }), /已作废/],
];

test("测试运行中或没通过时两个完成按钮不可点并注明原因，通过后可点", async () => {
  // 只显示 T-007 的卡片：全部视图里还有标题为「完成」的已完成任务 T-006，它的标题按钮会被按文字选中。
  const ui = page("#tasks/T-007"), b = ui.boxes;
  for (const [a, reason] of blockedCases) {
    ui.show("approve", a);
    for (const id of ["task-actions", "task-groups"]) {
      const buttons = finishButtons(ui, b[id]);
      assert.equal(buttons.length, 2);
      for (const button of buttons) {
        assert.ok(button.disabled);
        assert.match(button.title, reason);
        button.click();
      }
      assert.match(ui.text(b[id]), reason);
    }
    assert.equal(ui.calls.length, 0);  // 点了也不发请求
    ui.run('act(S.in_flight, "done", "完成"); askCommit(S.in_flight)');
    assert.equal(ui.calls.length, 0);
  }
  ui.show("approve", auto({ "T-007": passed }));
  for (const button of finishButtons(ui)) assert.ok(!button.disabled && !/测试/.test(button.title || ""));
  assert.match(finishButtons(ui).find((x) => ui.text(x) === "完成").title, /自己已经提交过时用/);  // A08：悬停说明用途
  assert.doesNotMatch(ui.text(b["task-actions"]), /不能完成|才能完成/);
  ui.reply();
  await ui.click("完成");
  assert.deepEqual(ui.calls.at(-1), ["POST", "/api/tasks/7/done", { reason: null }]);
});

test("没有配置 [tests] 的项目两个完成按钮不变", async () => {
  const ui = page();
  for (const a of [null, auto(undefined), auto({}), auto({}, { running: { task: "T-001", role: "test", since: "" } })]) {
    ui.show("approve", a);
    const buttons = finishButtons(ui);
    assert.equal(buttons.length, 2);
    for (const button of buttons) assert.ok(!button.disabled);
  }
  ui.reply(commit);
  await ui.click("提交并完成");
  assert.equal(ui.calls.at(-1)[1], "/api/tasks/7/commit-preview");
});

test("任务详情里的完成按钮同样受测试结果限制", async () => {
  const ui = page(), b = ui.boxes;
  ui.show("approve", auto({ "T-007": null }));
  ui.reply({ task: { ...ui.task, status: "approve" }, notes: [], events: [], packet: "" });
  await ui.click("查看交接包");
  const buttons = finishButtons(ui, b["d-actions"]);
  assert.equal(buttons.length, 2);
  for (const button of buttons) assert.ok(button.disabled);
  assert.match(ui.text(b["d-actions"]), /还没有通过/);
});

test("提交确认框打开后测试开始运行，确认按钮随之不可点", async () => {
  const ui = page(), b = ui.boxes;
  ui.show("approve", auto({ "T-007": passed }));
  ui.reply({ ...commit, tests: passed });
  await ui.click("提交并完成");
  assert.ok(b["commit-dialog"].open && !b["commit-ok"].disabled);
  ui.show("approve", auto({ "T-007": passed }, { running }));
  assert.ok(b["commit-ok"].disabled);
  ui.show("approve", auto({ "T-007": passed }));
  assert.ok(!b["commit-ok"].disabled);
});

test("审查页的提交并完成也看测试结果，状态变化时随之更新", async () => {
  const ui = page(), b = ui.boxes, submit = b["review-commit"];
  const files = [{ path: "a.js", status: "修改", added: 1, removed: 0 }];
  ui.show("approve", auto({ "T-007": null }));
  ui.reply({ key: "T-007", title: "t", implementers: "codex", reviewer: "claude", summary: "", message: "m", problems: [], version: "v", files });
  ui.reply({ lines: [] });
  ui.navigate("#review/T-007");
  await new Promise((resolve) => setImmediate(resolve));
  const check = (function find(node) {
    return typeof node === "string" ? null : node.tagName === "INPUT" ? node : Array.from(node.children).map(find).find(Boolean);
  })(b["review-files"]);
  check.check();
  assert.ok(submit.disabled);
  assert.match(b["review-tests"].textContent, /还没有通过/);
  for (const [a, reason] of blockedCases) {
    ui.show("approve", a);
    assert.ok(submit.disabled);
    assert.match(b["review-tests"].textContent, reason);
    assert.match(submit.title, reason);
  }
  ui.show("approve", auto({ "T-007": passed }));
  assert.ok(!submit.disabled);
  assert.equal(b["review-tests"].textContent, "");
  ui.show("approve", null);  // 没有配置 [tests]（或读不到自动流转状态）时只看审查进度
  assert.ok(!submit.disabled);
});

test("页面里不调用浏览器原生 prompt()", () => {
  const { chat } = require("./v5_dom");
  for (const source of [html, chat]) assert.doesNotMatch(source, /(?<![\w.])prompt\(|window\.prompt/);
});
