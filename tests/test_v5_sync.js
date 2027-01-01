// node --test tests/test_v5_sync.js
// T-114：同步的页面操作：同步规则、提交并同步的三种结论和两个选项、冲突提示、重新评审、防重复点击、失败原因、测试确认的勾选。
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { page, html, styles } = require("./v5_dom");

const COMMIT = "0123456789abcdef0123456789abcdef01234567", RULES = "同步规则", SYNC = "提交并同步", FINISH = "提交并完成", AGAIN = "重新评审";
const DIR = { path: "D:\\demo\\nexus-wt\\T-003", branch: "task/T-003", wait: "", main: [] };
const behind = (extra) => ({ count: 3, rules: [], problem: "", held: false, can: false, ...extra });
const task = (id, status, extra) => ({ id, key: `T-00${id}`, title: `任务${id}`, status, owner: null, implementers: "claude", has_wip: 0, updated_at: null, prepare: false,
  approve_manifest: status === "approve" ? "清单一" : null, ...extra });
const auto = (extra) => ({ enabled: false, owner: true, halt: "", tasks: {}, dirs: { "T-003": DIR }, max_rounds: 3, ...extra });
const waiting = (extra) => task(3, "approve", { behind: behind(), ...extra });

const preview = { message: "说明", task_md: true, files: [{ path: "x.js", status: "修改" }], problems: [], tests: null, committed: false, confirm_tests: true,
  merge: { target: "main", problems: ["目标分支 main 现在是 0123，请先「同步」"] } };
const judged = (result, extra) => ({ ...preview, sync: { result, problem: "", target: "main", commit: COMMIT, count: 3, rules: [], both: [], then: "test", choices: {}, ...extra } });
const CHOOSE = { rules: [".nexus/CONFIRMED.md", "SPEC.md"], choices: { unrelated: "unrelated-1a", review: "review-2b" } };
const CONFLICT = { result: "conflict", done: false, commit: COMMIT, count: 3, conflicts: ["src/a.js", "docs/b.md"], behind: 0, task: {} };

function open(tasks, { a = auto(), hash = "#tasks", store, worktree = true } = {}) {
  const ui = page(hash, store), b = ui.boxes;
  ui.set = (list, more = {}) => ui.renderState({ project_name: "cgm", project: "D:\\demo\\CGM", flow: { worktree, target: "main", problem: "" }, tasks: list,
    in_flight: structuredClone(list.find((t) => ["doing", "review", "reviewing", "approve"].includes(t.status)) || null) }, "a" in more ? more.a : a, ui.push);
  ui.all = (box, label) => ui.buttons(b[box]).filter((x) => ui.text(x) === label);
  ui.card = (key) => ui.run(`$("task-groups").querySelectorAll("article")`).find((x) => x["data-key"] === key);
  ui.card3 = () => ui.text(ui.card("T-003"));
  ui.press = (label, key = "T-003") => ui.buttons(ui.card(key)).find((x) => ui.text(x) === label).click();
  ui.radios = () => Array.from(b["commit-sync"].querySelectorAll("input"));
  ui.posts = () => ui.calls.filter(([method]) => method === "POST");
  ui.set(tasks);
  return ui;
}
async function opened(p, list = [waiting()], options) {  // 打开「提交并同步」的确认框
  const ui = open(list, options);
  ui.reply(p);
  await ui.press(SYNC);
  assert.ok(ui.boxes["commit-dialog"].open);
  return ui;
}

// ---------- 目标分支更新了 ----------

test("写明新了几个提交、改了哪些规则文件；只有待领取和待评审的有「同步规则」", () => {
  const rules = [".nexus/CONFIRMED.md", "SPEC.md"], can = behind({ rules, can: true });
  const ui = open([task(1, "todo", { behind: can }), task(2, "todo", { behind: behind({ count: 0 }) }), task(3, "review", { behind: can }), task(4, "blocked", { behind: behind() }), task(5, "todo")]);
  const says = /main 有 3 个新提交，这个任务里还没有。改过的规则文件：\.nexus\/CONFIRMED\.md、SPEC\.md/;
  for (const key of ["T-001", "T-003"]) assert.match(ui.text(ui.card(key)), says);
  assert.match(ui.text(ui.card("T-004")), /没有改规则文件。解除阻塞以后可以同步规则/);
  for (const key of ["T-002", "T-005"]) assert.doesNotMatch(ui.text(ui.card(key)), /新提交|同步/);
  assert.equal(ui.all("task-groups", RULES).length, 2);
  // 右栏：在途的写在当前任务里，待领取的单独列出来
  assert.match(ui.boxes.task.textContent, says);
  assert.match(ui.boxes["task-actions"].textContent, /main 比这些待领取的任务新T-001 任务1同步规则main 有 3 个新提交/);
  assert.equal(ui.all("task-actions", RULES).length, 2);
  for (const [status, why] of [["doing", /交还或提交以后才能同步规则/], ["reviewing", /评审结束以后才能同步/]]) {
    ui.set([task(3, status, { owner: "claude", behind: behind({ rules }) })]);
    assert.match(ui.card3(), why);
    assert.equal(ui.all("task-groups", RULES).length + ui.all("task-actions", RULES).length, 0);
  }
});

test("看不出有没有更新时写原因；上次断了的写明接着做；规则文件太多时只列前几个，悬停看全部", () => {
  const ui = open([task(1, "todo", { behind: behind({ count: 0, problem: "多半是改过历史" }) }), task(2, "todo", { behind: behind({ count: 0, held: true, can: true }) }),
    task(3, "review", { behind: behind({ can: true, rules: Array.from({ length: 12 }, (_, i) => `.nexus/${i}.md`) }) })]);
  assert.match(ui.text(ui.card("T-001")), /看不出 main 有没有新提交：多半是改过历史/);
  assert.match(ui.text(ui.card("T-002")), /上次同步规则没有做完.*做完之前不能领取.*再点一次「同步规则」接着做/);
  assert.match(ui.card3(), /\.nexus\/9\.md 等 12 个/);
  assert.doesNotMatch(ui.card3(), /\.nexus\/10\.md/);
  assert.ok(ui.run(`$("task-groups").querySelectorAll("div")`).some((x) => x.title?.includes(".nexus/11.md")));
});

test("同步规则：进行中不能重复点，做好了收起按钮；详情里也有", async () => {
  const ui = open([task(1, "todo", { behind: behind({ can: true }) }), task(3, "review", { behind: behind({ can: true }) })]), answer = ui.hold();
  const going = ui.press(RULES);
  for (const box of ["task-groups", "task-actions"]) {
    const [mine, other] = [ui.all(box, "正在同步规则…"), ui.all(box, RULES)];
    assert.deepEqual([mine.length, other.length], [1, 1], box);
    for (const b of [...mine, ...other]) { assert.ok(b.disabled); b.click(); }
    assert.match(other[0].title, /T-003 正在同步规则，结束后再点/);
  }
  await ui.run("syncRules(S.tasks[0])");  // 绕过按钮也不重复发
  ui.set([task(1, "todo", { behind: behind({ can: true }) }), task(3, "review", { behind: behind({ can: true }) })]);  // 期间的刷新不会让按钮又能点
  assert.ok(ui.all("task-groups", "正在同步规则…")[0].disabled);
  await answer({ done: true, count: 3, rules: [], commit: COMMIT, task: {} });
  await going;
  assert.deepEqual(ui.posts(), [["POST", "/api/tasks/3/sync-rules", {}]]);
  assert.equal(ui.boxes.toast.textContent, "T-003 已同步 main 的 3 个新提交");
  assert.equal(ui.refreshes(), 1);
  assert.doesNotMatch(ui.card3(), /同步|新提交/);
  assert.ok(!ui.all("task-groups", RULES)[0].disabled);
  ui.reply({ task: task(1, "todo"), notes: [], events: [], packet: "" });  // 详情接口不返回 behind
  await ui.run("openDetail(S.tasks[0])");
  assert.equal(ui.all("d-actions", RULES).length, 1);
  for (const name of ["sync-rules", "sync", "rereview"]) assert.equal(ui.run(`writeLimit("/api/tasks/1/${name}")`), 600);
});

test("同步规则失败：在任务旁边写后端给的原因，可以再试", async () => {
  const list = [task(1, "todo", { behind: behind({ can: true }) }), task(3, "review", { behind: behind({ can: true }) })], ui = open(list);
  ui.reply({ error: "T-001 没有同步规则。改了同一个文件：SPEC.md" }, 400);
  await ui.press(RULES, "T-001");
  const why = /没有同步规则：T-001 没有同步规则。改了同一个文件：SPEC\.md/;
  assert.match(ui.text(ui.card("T-001")), why);
  assert.match(ui.boxes["task-actions"].textContent, why);
  assert.doesNotMatch(ui.card3(), /没有同步规则/);
  assert.ok(ui.all("task-groups", RULES).every((b) => !b.disabled));
  ui.reply({ done: false, count: 0 });
  await ui.press(RULES, "T-001");
  assert.equal(ui.boxes.toast.textContent, "main 没有新提交，不用同步");
  assert.doesNotMatch(ui.text(ui.card("T-001")), why);
});

// ---------- 提交并同步 ----------

test("目标分支前进了才换成「提交并同步」；没有前进、已经合并过的和以前一样", () => {
  const ui = open([waiting()]), labels = () => ["task-groups", "task-actions"].map((box) => [ui.all(box, SYNC).length, ui.all(box, FINISH).length]);
  assert.deepEqual(labels(), [[1, 0], [1, 0]]);
  assert.match(ui.card3(), /main 有 3 个新提交.*要先同步才能合并/);
  assert.match(ui.all("task-actions", "完成")[0].title, /要先点「提交并同步」/);
  ui.set([waiting({ merge: { step: "committed", text: "还没有合并到 main" } })]);
  assert.match(ui.card3(), /还没有合并到 main。再点一次「提交并同步」接着做/);
  ui.set([waiting({ merge: { step: "merged", text: "已合并到 main，还没有标记完成" } })]);  // 多出来的提交就是那次合并
  assert.deepEqual(labels(), [[0, 1], [0, 1]]);
  assert.match(ui.card3(), /再点一次「提交并完成」接着做/);
  assert.doesNotMatch(ui.card3(), /新提交/);
  ui.set([waiting({ behind: behind({ count: 0 }) })]);
  assert.deepEqual(labels(), [[0, 1], [0, 1]]);
  assert.doesNotMatch(ui.card3(), /新提交|同步/);
});

for (const [result, extra, what, why] of [
  ["keep", {}, /同步以后不用重新测试，也不用重新评审/, /只改了 \.nexus\/ 下的文件，测试命令也没有变/],
  ["test", {}, /同步以后要重新测试，不用重新评审/, /没有改过同一个文件/],
  ["review", { both: ["src/a.js"] }, /同步以后要重新评审，评审通过以后还要重新测试/, /都改过下面的文件.*src\/a\.js/],
  ["review", { merged: true }, /同步以后要重新评审/, /任务分支上有评审没看过的内容/],
]) test(`结论 ${result}${extra.merged ? "（人自己合并过）" : ""}：确认框写明要做什么和原因，确认后只发同步请求`, async () => {
  const ui = await opened(judged(result, extra)), b = ui.boxes;
  assert.equal(b["commit-title"].textContent, "提交并同步 T-003");
  assert.match(b["commit-sync"].textContent, what);
  assert.match(b["commit-sync"].textContent, why);
  assert.match(b["commit-after"].textContent, /这次只同步，不合并到目标分支，也不标记完成/);
  assert.match(b["commit-merge"].textContent, /先提交到任务分支，再把 main 的 3 个新提交合并进任务分支/);
  assert.equal(b["commit-blockers"].textContent, "");  // 「请先同步」现在就在做
  assert.deepEqual([ui.radios().length, b["commit-ok"].textContent, b["commit-ok"].disabled], [0, SYNC, true]);
  b["commit-tests"].check();
  assert.ok(!b["commit-ok"].disabled);
  ui.reply({ result, done: true, behind: result === "test" ? 2 : 0, conflicts: [], commit: COMMIT, count: 3, task: {} });
  await b["commit-ok"].click();
  assert.deepEqual(ui.posts(), [["POST", "/api/tasks/3/sync", { message: "说明", tests_confirmed: true }]]);
  assert.match(b.toast.textContent, { keep: /已同步，不用重新测试$/, test: /已同步，要重新测试；main 又有 2 个新提交，要再同步一次/, review: /已同步，回到待评审$/ }[result]);
  assert.ok(!b["commit-dialog"].open);
});

test("要人选择：列出规则文件，两个选项都不预选，没选不能继续；选了哪个就带哪个凭据", async () => {
  for (const [index, ticket] of [[0, "unrelated-1a"], [1, "review-2b"]]) {
    const ui = await opened(judged("choose", CHOOSE)), b = ui.boxes, said = b["commit-sync"].textContent;
    assert.match(said, /要由你选择.*main 的新提交改了下面的规则文件.*\.nexus\/CONFIRMED\.md.*SPEC\.md.*和本任务无关：不用重新评审，要重新测试.*重新评审：回到待评审/);
    assert.deepEqual(ui.radios().map((r) => [r.type, r.name, r.value, !!r.checked]), [["radio", "sync-choice", "unrelated", false], ["radio", "sync-choice", "review", false]]);
    b["commit-tests"].check();
    assert.ok(b["commit-ok"].disabled);
    b["commit-ok"].click();
    await ui.run("confirmation.valid() && confirmation.submit()");
    assert.deepEqual(ui.posts(), []);
    ui.radios()[index].check();
    assert.ok(!b["commit-ok"].disabled);
    ui.reply({ result: "test", done: true, behind: 0 });
    await b["commit-ok"].click();
    assert.deepEqual(ui.posts(), [["POST", "/api/tasks/3/sync", { message: "说明", tests_confirmed: true, choice: ticket }]]);
  }
});

test("重新打开确认框时上次的选择不留下；「和本任务无关」以后也不用测试的写明", async () => {
  const ui = await opened(judged("choose", CHOOSE)), b = ui.boxes;
  b["commit-tests"].check();
  ui.radios()[0].check();
  b["commit-dialog"].escape();
  ui.reply(judged("choose", { ...CHOOSE, then: "keep" }));
  await ui.press(SYNC);
  b["commit-tests"].check();
  assert.ok(b["commit-ok"].disabled && ui.radios().every((r) => !r.checked));
  assert.match(b["commit-sync"].textContent, /和本任务无关：不用重新评审，也不用重新测试/);
  ui.radios()[0].check();
  ui.reply({ result: "choose", done: false });  // 点下去之前规则文件又变了
  await b["commit-ok"].click();
  assert.match(b.toast.textContent, /没有同步：main 又改了规则文件，请重新打开确认框选择/);
});

test("同步期间按钮不能重复点、不能取消；失败时确认框留着，写后端给的原因", async () => {
  const ui = await opened(judged("test")), b = ui.boxes, answer = ui.hold();
  b["commit-tests"].check();
  const going = b["commit-ok"].click();
  assert.deepEqual([b["commit-ok"].disabled, b["commit-cancel"].disabled, b["commit-ok"].textContent], [true, true, "同步中…"]);
  b["commit-ok"].click();
  b["commit-dialog"].escape();
  await ui.run("syncRules(S.tasks[0])");
  assert.ok(b["commit-dialog"].open);
  assert.equal(ui.posts().length, 1);
  await answer({ error: "任务目录里有没提交的同名文件" }, 400);
  await going;
  assert.equal(b["commit-error"].textContent, "T-003 没有同步：任务目录里有没提交的同名文件");
  assert.deepEqual([b["commit-dialog"].open, b["commit-ok"].disabled, b["commit-ok"].textContent, ui.refreshes()], [true, false, SYNC, 1]);
});

test("看不出结论：写原因，不能继续；已经合并过、只差标记完成的照常完成", async () => {
  const ui = await opened(judged(null, { problem: "任务目录里有一次没做完的合并" })), b = ui.boxes;
  b["commit-tests"].check();
  assert.match(b["commit-problems"].textContent, /现在不能同步，请先处理：\n· 任务目录里有一次没做完的合并/);
  assert.ok(b["commit-ok"].disabled);
  b["commit-dialog"].escape();
  ui.reply({ ...judged(null, { problem: "不用同步" }), committed: true, confirm_tests: false, merge: { target: "main", problems: [] } });
  await ui.press(SYNC);
  assert.equal(b["commit-title"].textContent, "提交并完成 T-003");
  assert.ok(!b["commit-ok"].disabled && b["commit-problems"].textContent === "");
});

test("页面状态过时也按刚读到的结论：点「提交并完成」时目标分支刚前进，确认框就是同步", async () => {
  const ui = open([waiting({ behind: behind({ count: 0 }) })]), b = ui.boxes;
  ui.reply(judged("test"));
  await ui.press(FINISH);
  assert.equal(b["commit-title"].textContent, "提交并同步 T-003");
  b["commit-dialog"].escape();
  ui.reply({ ...judged("none", { count: 0 }), merge: { target: "main", problems: [] } });  // 没有前进：和以前一样
  await ui.press(FINISH);
  assert.equal(b["commit-title"].textContent + b["commit-ok"].textContent, "提交并完成 T-003提交并完成");
  assert.equal(b["commit-intro"].textContent + b["commit-md"].textContent + b["commit-after"].textContent,
    "只提交评审通过时改动清单里的文件，以及 .nexus/tasks/T-003.md。提交后自动核对并标记完成，不推送。");
  assert.equal(b["commit-sync"].textContent, "");
});

test("审查页的按钮也换成「提交并同步」，同步后转到这个任务", async () => {
  const ui = open([waiting()]), b = ui.boxes;
  ui.reply({ key: "T-003", title: "t", implementers: "claude", reviewer: "codex", summary: "", message: "m", problems: [], version: "v", files: [{ path: "a.js", status: "修改", added: 1, removed: 0 }] });
  ui.reply({ lines: [] });
  ui.navigate("#review/T-003");
  await ui.flush();
  assert.equal(b["review-commit"].textContent, SYNC);
  Array.from(b["review-files"].querySelectorAll("input"))[0].check();
  ui.reply(judged("test"));
  await b["review-commit"].click();
  b["commit-tests"].check();
  ui.reply({ result: "test", done: true, behind: 0 });
  await b["commit-ok"].click();
  assert.equal(ui.location.hash, "#tasks/T-003");
});

// ---------- 冲突 ----------

async function clashed(options) {
  const ui = await opened(judged("test"), [waiting()], options);
  ui.boxes["commit-tests"].check();
  ui.reply(CONFLICT);
  await ui.boxes["commit-ok"].click();
  ui.set([waiting()]);
  return ui;
}

test("有冲突：列出文件和处理步骤（目录、提交、再点重新评审），任务卡和右栏都有", async () => {
  const ui = await clashed();
  assert.equal(ui.boxes.toast.textContent, "T-003 和 main 有冲突，没有同步");
  const steps = /有冲突的文件：src\/a\.jsdocs\/b\.md处理步骤：进入任务目录 D:\\demo\\nexus-wt\\T-003合并 main 的提交：git merge 0123456789ab改好有冲突的文件，全部提交（git commit）回到这里点「重新评审」/;
  assert.match(ui.card3(), steps);
  assert.match(ui.boxes.task.textContent, steps);
  for (const box of ["task-groups", "task-actions"]) {
    assert.match(ui.all(box, AGAIN)[0].className, /primary/);
    assert.doesNotMatch(ui.all(box, SYNC)[0].className, /primary/);
  }
  ui.set([waiting({ behind: behind({ count: 5 }) })]);  // 后来又前进了：重新评审要求合并最新的
  assert.match(ui.card3(), /main 后来又有新提交，合并它最新的提交：git merge main/);
  ui.set([waiting()], { a: null });
  assert.match(ui.card3(), /读不到 T-003 的位置/);
});

test("冲突提示刷新页面还在；同步好了、打回后又通过（清单换了）就没有了", async () => {
  const data = new Map(), store = { getItem: (k) => data.get(k) ?? null, setItem: (k, v) => data.set(k, v) };
  await clashed({ store });
  const ui = open([waiting()], { store });
  assert.match(ui.card3(), /有冲突的文件/);
  for (const other of [waiting({ behind: behind({ count: 0 }) }), waiting({ approve_manifest: "清单二" }), task(3, "review", { behind: behind() })]) {
    ui.set([other]);
    assert.doesNotMatch(ui.card3(), /冲突|处理步骤/);
    assert.equal(ui.all("task-groups", AGAIN).length, 0);
  }
  data.set([...data.keys()].find((k) => k.includes("conflict")), "{坏的");
  assert.doesNotMatch(open([waiting()], { store }).card3(), /冲突/);
});

test("重新评审：不能重复点；没合并好时写后端给的原因，提示还在；成功后去掉提示", async () => {
  const ui = await clashed(), answer = ui.hold(), before = ui.posts().length;
  const going = ui.press(AGAIN);
  const doing = ui.all("task-groups", "正在重新评审…")[0];
  assert.ok(doing.disabled && ui.all("task-groups", SYNC)[0].disabled && ui.all("task-groups", "完成")[0].disabled);
  doing.click();
  await ui.run("rereview(S.tasks[0]); askCommit(S.tasks[0])");
  assert.equal(ui.posts().length, before + 1);
  await answer({ error: "任务分支里还没有目标分支 main 最新的 3 个提交" }, 400);
  await going;
  assert.match(ui.card3(), /没有重新评审：任务分支里还没有目标分支 main 最新的 3 个提交/);
  assert.match(ui.card3(), /有冲突的文件/);
  ui.reply({ done: true, result: "review", task: {} });
  await ui.press(AGAIN);
  assert.deepEqual(ui.posts().at(-1), ["POST", "/api/tasks/3/rereview", {}]);
  assert.equal(ui.boxes.toast.textContent, "T-003 已回到待评审");
  assert.doesNotMatch(ui.card3(), /冲突/);
});

// ---------- 「我已跑过全量测试」（CONFIRMED.md「G5 预算调整」） ----------

const level = waiting({ behind: behind({ count: 0 }) }), synced = { ...judged("none", { count: 0 }), committed: true, merge: { target: "main", problems: [] } };

test("提交并完成：同步后没有测试结果，要勾选才能合并，并传给后端；配置了 [tests] 还没通过时也能勾选", async () => {
  for (const a of [auto(), auto({ tests: { "T-003": null } })]) {
    const ui = open([level], { a }), b = ui.boxes;
    ui.reply(synced);
    await ui.press(FINISH);
    assert.ok(!b["commit-tests-row"].hidden && b["commit-msg"].hidden && b["commit-ok"].disabled);
    b["commit-tests"].check();
    ui.reply({ commit: COMMIT, clean: { status: "已清理" } });
    await b["commit-ok"].click();
    assert.deepEqual(ui.posts(), [["POST", "/api/tasks/3/commit", { message: "说明", tests_confirmed: true }]]);
    ui.set([level], { a: auto({ tests: { "T-003": null }, running: { task: "T-003", role: "test", since: "" } }) });  // 正在跑的时候照旧挡住
    assert.ok(ui.all("task-groups", FINISH)[0].disabled && ui.all("task-groups", "完成")[0].disabled);
  }
});

test("完成：要确认测试时先勾选，不用时直接发；核对不一致后「仍然完成」接着带上", async () => {
  const ui = open([level]), b = ui.boxes;
  ui.reply({ ...synced, confirm_tests: false });
  ui.reply({ clean: { status: "已清理" } });
  await ui.press("完成");
  await ui.flush();
  assert.deepEqual(ui.posts(), [["POST", "/api/tasks/3/done", { reason: null }]]);
  assert.ok(!b["commit-dialog"].open);
  ui.reply(synced);
  await ui.press("完成");
  assert.equal(b["commit-title"].textContent + b["commit-ok"].textContent, "完成 T-003完成");
  assert.ok(b["commit-msg"].hidden && !b["commit-tests-row"].hidden && b["commit-ok"].disabled);
  b["commit-tests"].check();
  ui.reply({ detail: "不一致", mismatch: [{ path: "a", reason: "内容不同" }], more: 0 }, 409);
  await b["commit-ok"].click();
  assert.deepEqual(ui.posts().at(-1), ["POST", "/api/tasks/3/done", { reason: null, tests_confirmed: true }]);
  assert.ok(b["force-dialog"].open);
  ui.reply({});
  await b["force-ok"].click();
  assert.deepEqual(ui.posts().at(-1), ["POST", "/api/tasks/3/done", { reason: null, force: true, tests_confirmed: true }]);
});

test("提交并同步：有测试结果时不用勾选；内容已经提交过的可以勾选但不强制", async () => {
  const ui = await opened({ ...judged("test"), tests: { passed: 5, seconds: 1 }, confirm_tests: false }), b = ui.boxes;
  assert.ok(b["commit-tests-row"].hidden && !b["commit-ok"].disabled);
  b["commit-dialog"].escape();
  ui.reply({ ...judged("test"), committed: true });
  await ui.press(SYNC);
  assert.ok(!b["commit-tests-row"].hidden && b["commit-msg"].hidden && !b["commit-ok"].disabled);
  assert.match(b["commit-intro"].textContent, /已经提交到任务分支/);
  b["commit-tests"].check();
  ui.reply({ result: "test", done: true, behind: 0 });
  await b["commit-ok"].click();
  assert.equal(ui.posts().at(-1)[2].tests_confirmed, true);
});

// ---------- 其他 ----------

test("没启用独立目录的项目：文字、按钮、确认框和请求与以前相同", async () => {
  const list = [task(1, "todo"), task(3, "approve"), task(4, "blocked"), task(5, "done")], ui = open(list, { a: auto({ dirs: {} }), worktree: false }), b = ui.boxes;
  const said = ["task-groups", "task-actions", "task", "auto-note"].map((id) => b[id].textContent).join("");
  assert.doesNotMatch(said, /同步|新提交|冲突|重新评审|main/);
  assert.deepEqual(ui.buttons().map(ui.text), [FINISH, "完成", "查看交接包", "复制指令", "打回", "阻塞"]);
  assert.deepEqual(["完成", FINISH].map((x) => ui.all("task-actions", x)[0].title || ""), ["自己已经提交过时用：核对后只标记完成，不再提交", ""]);
  ui.reply({ message: "说明", task_md: true, files: [{ path: "x.js", status: "修改" }], problems: [], tests: null });
  await ui.press(FINISH);
  const shown = ["title", "intro", "md", "after", "files", "merge", "sync", "problems", "blockers", "ok"].map((x) => b["commit-" + x].textContent);
  assert.deepEqual(shown, ["提交并完成 T-003", "只提交评审通过时改动清单里的文件", "，以及 .nexus/tasks/T-003.md", "。提交后自动核对并标记完成，不推送。", "修改  x.js", "", "", "", "", FINISH]);
  assert.ok(!b["commit-tests-row"].hidden && b["commit-ok"].disabled);
  b["commit-tests"].check();
  ui.reply({ detail: "不一致", mismatch: [{ path: "a", reason: "内容不同" }], more: 0 }, 409);
  await b["commit-ok"].click();
  ui.reply({});
  await b["force-ok"].click();
  assert.deepEqual(ui.posts().at(-1), ["POST", "/api/tasks/3/done", { reason: null, force: true }]);
  ui.reply({});
  await ui.press("完成");  // 不先读 commit-preview，直接发
  assert.deepEqual(ui.calls.slice(-2).map((c) => c[1]), ["/api/tasks/3/done", "/api/tasks/3/done"]);
  assert.deepEqual(ui.posts().at(-1)[2], { reason: null });
});

test("接力线：同步后回到待评审写成同步，不写成确认并提交", () => {
  const e = (actor, action, from_status, to_status) => ({ actor, action, from_status, to_status, created_at: "2026-01-01T00:00:00Z" });
  const events = [e("human", "create", null, "todo"), e("claude", "claim", "todo", "doing"), e("claude", "submit", "doing", "review"), e("codex", "claim", "review", "reviewing"),
    e("codex", "review_pass", "reviewing", "approve"), e("human", "sync", "approve", "approve"), e("human", "resync", "approve", "review")];
  const ui = page();
  ui.run(`events = ${JSON.stringify(events)}`);
  assert.deepEqual(Array.from(ui.run(`trailSteps(events, { key: "T-003", status: "review" }).filter((x) => x.k === "past").map(stepName)`)),
    ["你创建", "Claude 首次实现", "Codex 第 1 轮通过", "你同步目标分支，重新评审"]);
});

test("静态页面：按钮默认文字不变；长路径能换行", () => {
  assert.match(html, /id="commit-ok" class="btn primary" type="button" disabled>提交并完成</);
  const css = styles(html);
  assert.match(css, /dialog \{[^}]*overflow-wrap: anywhere/);
  assert.match(css, /#task-view \{[^}]*overflow-wrap: anywhere/);
});
