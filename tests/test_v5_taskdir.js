// node --test tests/test_v5_taskdir.js
// T-109：任务独立目录的页面操作：准备工作目录、两种复制指令、两种完成提示、设置页的只读说明。
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { page, html, instruction, styles } = require("./v5_dom");

const ON = { worktree: true, target: "main", problem: "" }, OFF = { ...ON, worktree: false };
const DIR = { path: "D:\\demo\\nexus-wt\\T-003", branch: "task/T-003", wait: "", main: [] };
const PREPARE = "准备工作目录";
const task = (id, status, extra) => ({ id, key: `T-00${id}`, title: `任务${id}`, status, owner: null, implementers: "", has_wip: 0, updated_at: null, prepare: false, ...extra });
const auto = (extra) => ({ enabled: false, owner: true, halt: "", tasks: {}, dirs: {}, max_rounds: 3, ...extra });

function open(tasks, { flow = ON, a = auto(), hash = "#tasks" } = {}) {
  const ui = page(hash), b = ui.boxes;
  ui.set = (list, more = {}) => ui.renderState({ project_name: "cgm", project: "D:\\demo\\CGM", flow: more.flow || flow, tasks: list,
    in_flight: list.find((t) => ["doing", "review", "reviewing", "approve"].includes(t.status)) || null }, "a" in more ? more.a : a, ui.push);
  ui.all = (box, label) => ui.buttons(b[box]).filter((x) => ui.text(x) === label);
  ui.card = (key) => ui.run(`$("task-groups").querySelectorAll("article")`).find((x) => x["data-key"] === key);
  ui.press = (key, label) => ui.buttons(ui.card(key)).find((x) => ui.text(x) === label).click();
  ui.posts = () => ui.calls.filter(([method]) => method === "POST").map(([, url]) => url);
  ui.set(tasks);
  return ui;
}

test("能准备的任务在任务页和右栏都有按钮，不能准备的没有；有在途任务时右栏照样列出来", () => {
  const ui = open([task(1, "todo", { prepare: true }), task(2, "todo"), task(3, "doing", { owner: "claude", implementers: "claude" }), task(4, "blocked")]);
  assert.deepEqual(["T-001", "T-002", "T-003", "T-004"].map((key) => ui.text(ui.card(key)).includes(PREPARE)), [true, false, false, false]);
  assert.equal(ui.all("task-actions", PREPARE).length, 1);
  assert.match(ui.boxes["task-actions"].textContent, /T-001 任务1准备工作目录$/);  // 排在当前任务的操作后面
  ui.set([task(1, "todo", { prepare: true }), task(2, "todo", { prepare: true })]);  // 没有在途任务
  assert.equal(ui.all("task-actions", PREPARE).length, 2);
});

test("详情里的任务没有 prepare 字段，按钮照样有", async () => {
  const ui = open([task(1, "todo", { prepare: true })]), { prepare, ...plain } = task(1, "todo");
  ui.reply({ task: plain, notes: [], events: [], packet: "" });
  await ui.run(`openDetail(S.tasks[0])`);
  assert.equal(ui.all("d-actions", PREPARE).length, 1);
});

test("建立期间不能重复点，别的任务也先不能点；建好后按钮收起", async () => {
  const ui = open([task(1, "todo", { prepare: true }), task(2, "todo", { prepare: true })]), answer = ui.hold();
  const [first] = ui.all("task-groups", PREPARE), going = first.click();
  for (const box of ["task-groups", "task-actions"]) {
    assert.deepEqual([ui.all(box, "正在准备…").length, ui.all(box, PREPARE).length], [1, 1], box);
    for (const b of [...ui.all(box, "正在准备…"), ...ui.all(box, PREPARE)]) { assert.ok(b.disabled, box); b.click(); }
  }
  assert.match(ui.all("task-actions", PREPARE)[0].title, /正在准备 T-001，结束后再点/);
  await ui.run(`prepareDir(S.tasks[0])`);  // 绕过按钮也不重复发
  ui.set([task(1, "todo", { prepare: true }), task(2, "todo", { prepare: true })]);  // 期间的刷新不会让按钮又能点
  assert.ok(ui.all("task-groups", "正在准备…")[0].disabled);
  assert.deepEqual(ui.posts(), ["/api/tasks/1/prepare"]);
  await answer({ worktree: DIR.path, branch: DIR.branch });
  await going;
  assert.deepEqual(ui.posts(), ["/api/tasks/1/prepare"]);
  assert.equal(ui.refreshes(), 1);
  assert.equal(ui.boxes.toast.textContent, "T-001 的工作目录已准备好");
  assert.equal(ui.all("task-actions", "正在准备…").length, 0);
  assert.doesNotMatch(ui.text(ui.card("T-001")), /准备/);
  assert.ok(!ui.all("task-actions", PREPARE)[0].disabled);
  assert.equal(ui.run(`writeLimit("/api/tasks/1/prepare")`), 600);  // 大仓库检出很慢，不能 15 秒就算没有收到结果
});

test("失败时在任务旁边写后端给的原因，可以再试；再点一次、建好了就去掉", async () => {
  const ui = open([task(1, "todo", { prepare: true }), task(2, "todo", { prepare: true })]);
  ui.reply({ error: "分支 task/T-001 已经存在，没有覆盖" }, 400);
  await ui.press("T-001", PREPARE);
  const why = /没有准备好工作目录：分支 task\/T-001 已经存在，没有覆盖/;
  assert.match(ui.text(ui.card("T-001")), why);
  assert.match(ui.boxes["task-actions"].textContent, why);
  assert.doesNotMatch(ui.text(ui.card("T-002")), /没有准备好/);
  assert.ok(ui.all("task-actions", PREPARE).every((b) => !b.disabled));
  // 失败以后主目录又切走了：按钮收起，原因还在
  ui.set([task(1, "todo"), task(2, "todo")], { flow: { ...ON, problem: "主目录现在在分支 x 上" } });
  assert.match(ui.text(ui.card("T-001")), why);
  assert.match(ui.boxes["task-actions"].textContent, why);
  assert.equal(ui.boxes["auto-note"].textContent, "现在不能准备工作目录：主目录现在在分支 x 上");
  ui.set([task(1, "todo", { prepare: true })]);
  const answer = ui.hold(), going = ui.press("T-001", PREPARE);
  assert.doesNotMatch(ui.text(ui.card("T-001")), /没有准备好/);
  await answer({}, 400);
  await going;
  ui.set([task(1, "todo")], { a: auto({ dirs: { "T-001": DIR } }) });
  assert.doesNotMatch(ui.boxes["task-actions"].textContent + ui.text(ui.card("T-001")), /没有准备好/);
});

test("复制指令：有任务目录的写明先进入目录；启用前就开始的任务和以前一样", async () => {
  const ui = open([task(3, "doing", { owner: "claude", implementers: "claude" }), task(4, "todo", { implementers: "codex" })],
    { a: auto({ dirs: { "T-003": DIR } }) });
  await ui.press("T-003", "复制指令");
  const text = ui.copied.pop();
  assert.ok(text.startsWith("先进入工作目录 D:\\demo\\nexus-wt\\T-003（分支 task/T-003）再开始，"), text);
  assert.match(text, /claim_task\("T-003"\)/);
  assert.match(text, /先确认返回的项目名是 CGM，然后按 AGENTS\.md 执行。$/);  // 目录名是 T-003，不能再说「与当前工作区一致」
  await ui.press("T-004", "复制指令");
  assert.equal(ui.copied.pop(), instruction("T-004", "nexus-cgm_nexus"));
  assert.equal(ui.boxes["task-error"].textContent, "");
});

test("启用后还没准备的：不复制，提示先准备；读不到任务目录时也不复制", async () => {
  const ui = open([task(1, "todo", { prepare: true }), task(4, "blocked"), task(5, "todo", { implementers: "codex" })]), said = () => ui.boxes["task-error"].textContent;
  await ui.press("T-001", "复制指令");
  assert.equal(said(), "T-001 还没有工作目录，没有复制指令。请先点「准备工作目录」，建好后再复制");
  assert.match(ui.boxes.toast.textContent, /先准备 T-001 的工作目录/);
  await ui.press("T-004", "复制指令");
  assert.match(said(), /请先解除阻塞，再点「准备工作目录」/);
  for (const flow of [{ ...ON, problem: "主目录不在 main 上" }, { ...OFF, target: "", problem: "主目录不在 main 上" }]) {  // 第二种：flow.toml 读不了，新任务同样不能领取
    ui.set([task(1, "todo")], { flow });
    await ui.press("T-001", "复制指令");
    assert.match(said(), /T-001 还没有工作目录.*现在也不能准备：主目录不在 main 上/);
  }
  ui.set([task(5, "todo", { implementers: "codex" })], { a: null });
  await ui.press("T-005", "复制指令");
  assert.match(said(), /读不到 T-005 的任务目录/);
  assert.deepEqual(ui.copied, []);
  ui.set([task(5, "todo", { implementers: "codex" })]);
  await ui.press("T-005", "复制指令");
  assert.equal(ui.copied.length, 1);
  assert.equal(said(), "");  // 复制成功后去掉上次的提示
});

test("「完成」的提示：有任务目录的写明核对、合并和清理，没有的不变", () => {
  const ui = open([task(3, "approve", { implementers: "claude" })]), titles = () => ["task-groups", "task-actions"].map((box) => ui.all(box, "完成")[0].title);
  const old = "自己已经提交过时用：核对后只标记完成，不再提交", long = "先核对任务分支上的提交，再合并、标记完成并清理";
  assert.deepEqual(titles(), [old, old]);
  ui.set([task(3, "approve", { implementers: "claude" })], { a: auto({ dirs: { "T-003": DIR } }) });
  assert.deepEqual(titles(), [long, long]);
  ui.set([task(3, "approve", { implementers: "claude", merge: { step: "committed", text: "已提交到任务分支 task/T-003，还没有合并到 main" } })], { a: null });  // 读不到自动流转时看合并进度
  assert.deepEqual(titles(), [long, long]);
  assert.match(ui.boxes.task.textContent, /还没有合并到 main。再点一次「提交并完成」接着做/);  // 右栏也写做到哪一步
  ui.set([task(3, "approve", { implementers: "claude" })], { a: auto({ dirs: { "T-003": DIR }, tests: { "T-003": null } }) });
  assert.match(titles()[0], /全量测试还没有通过/);  // 不能完成的原因仍然优先
});

test("没启用的项目：文字、按钮、复制的指令和没有这个功能时完全一样", async () => {
  const kinds = [["todo"], ["todo", { implementers: "codex", has_wip: 1 }], ["approve", { implementers: "claude" }], ["blocked"], ["done", { implementers: "claude" }]];
  const list = kinds.map(([status, extra], i) => task(i + 1, status, extra));
  const ui = open(list, { flow: OFF }), regions = ["task-groups", "task-actions", "task", "auto-note", "list-feedback"];
  const look = () => regions.map((id) => [ui.boxes[id].textContent, ui.buttons(ui.boxes[id]).map((b) => [ui.text(b), !!b.disabled, b.title])]);
  const now = look();
  ui.renderState({ project_name: "cgm", tasks: list.map(({ prepare, ...t }) => t), in_flight: list[2] }, auto({ dirs: undefined }), ui.push);  // 以前的接口没有这些字段
  assert.deepEqual(look(), now);
  assert.doesNotMatch(JSON.stringify(now), /工作目录|任务目录|任务分支/);
  assert.deepEqual(ui.buttons().map(ui.text), ["提交并完成", "完成", "查看交接包", "复制指令", "打回", "阻塞"]);
  ui.set(list);
  for (const t of list) {
    await ui.press(t.key, "复制指令");
    assert.equal(ui.copied.pop(), instruction(t.key, "nexus-cgm_nexus"));
  }
});

test("设置页的自动流转里写明有没有启用和目标分支，只读", () => {
  const part = (flow, a = auto()) => {
    const ui = open([], { flow, a, hash: "#settings" });
    const box = ui.run(`Array.from($("settings-sections").querySelectorAll("div")).find((x) => x.className === "setting-part" && x.textContent.startsWith("任务独立目录"))`);
    return [ui.text(box), ui.buttons(box).map(ui.text), ui.run("autoBox").contains(box), box.querySelectorAll("input, select, textarea").length];
  };
  const [on, buttons, inside, inputs] = part({ ...ON, target: "release" });
  assert.match(on, /受保护文件\.nexus\/flow\.toml/);
  assert.match(on, /有没有启用已启用.*目标分支release.*由人改 \.nexus\/flow\.toml 并提交/);
  assert.deepEqual([buttons, inside, inputs], [["复制路径"], true, 0]);
  assert.match(part(OFF)[0], /有没有启用没有启用.*目标分支main/);
  assert.match(part(OFF, { ...auto(), halt: "未配置自动流转" })[0], /有没有启用没有启用/);  // 没配置自动流转的项目也写
  assert.match(part({ ...ON, problem: "主目录不在 main 上" })[0], /已启用.*现在不能准备主目录不在 main 上/);
  const [broken] = part({ worktree: false, target: "", problem: "不是合格的 TOML" });
  assert.match(broken, /有没有启用读不出来目标分支未知现在不能准备不是合格的 TOML/);
  assert.doesNotMatch(broken, /没有启用：/);
});

test("路径很长时在右栏里换行，标题太长时截断，不挤掉按钮", () => {
  const css = styles(html);
  assert.match(css, /#task, #task-actions \{ overflow-wrap: anywhere; \}/);
  assert.match(css, /\.prep \{ max-height: 240px; overflow: hidden auto;/);
  assert.match(css, /\.attention-row span \{ flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis;/);
});
