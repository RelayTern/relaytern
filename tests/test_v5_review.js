"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { html, page, storage, styles } = require("./v5_dom");

const payload = "<img src=x onerror=alert(1)>";
const data = {
  key: "T-007", title: payload, implementers: "codex", reviewer: "claude", summary: payload,
  message: "feat: " + payload, problems: [], version: "abc",
  files: [
    { path: "目录/空 格&+?#" + payload, status: "修改", added: 1, removed: 1 },
    { path: "new.bin", status: "新增", added: 0, removed: 0, binary: true },
  ],
};
const content = { lines: [
  { kind: "hunk", old: null, new: null, text: "@@ -1 +1 @@" },
  { kind: "del", old: 1, new: null, text: "old" },
  { kind: "add", old: null, new: 1, text: payload },
] };
const tick = () => new Promise((resolve) => setImmediate(resolve));
function find(node, tag) {
  if (typeof node === "string") return [];
  return node.tagName === tag ? [node] : Array.from(node.children).flatMap((n) => find(n, tag));
}
async function enter(ui, preview = data, file = content) {
  ui.reply(preview);
  ui.reply(file);
  ui.navigate("#review/T-007");
  await tick();
  return find(ui.boxes["review-files"], "INPUT");
}

test("两个待确认卡片均可进入审查，离开后恢复任务或工作台，路径按原文编码", async () => {
  const ui = page("#tasks/flight"), b = ui.boxes;
  const links = (id) => find(b[id], "A").filter((a) => a.textContent === "审查改动");
  for (const id of ["task-groups", "task-actions"]) assert.equal(links(id)[0].href, "#review/T-007");
  ui.reply(data);
  ui.reply(content);
  links("task-groups")[0].click();
  await tick();
  assert.ok(!b["review-view"].hidden && b.workbench.hidden && b.execution.hidden && b["task-view"].hidden);
  assert.deepEqual(ui.calls.map((c) => c[1]), ["/api/tasks/7/diff", "/api/tasks/7/diff/file?path=" + encodeURIComponent(data.files[0].path)]);
  ui.navigate("#tasks");
  assert.ok(b["review-view"].hidden && !b["task-view"].hidden);
  ui.navigate("#");
  assert.ok(!b.workbench.hidden && !b.execution.hidden);
  ui.show("review");
  assert.equal(links("task-actions").length, 0);
});

test("全部勾选才可打开原提交确认框，仍需勾选全量测试", async () => {
  const ui = page(), b = ui.boxes, submit = b["review-commit"];
  const [a, c] = await enter(ui);
  assert.ok(submit.disabled);
  a.check();
  assert.ok(submit.disabled);
  assert.equal(b["review-count"].textContent, "人工审查进度 1 / 2");
  submit.click();
  assert.equal(ui.calls.length, 2);
  c.check();
  assert.ok(!submit.disabled);
  a.checked = false;
  a.onchange();
  assert.ok(submit.disabled);
  a.check();
  ui.reply(data);
  await submit.click();
  assert.equal(ui.calls.at(-1)[1], "/api/tasks/7/commit-preview");
  assert.ok(b["commit-dialog"].open && b["commit-ok"].disabled && !b["commit-tests"].checked);
  assert.equal(b["commit-msg"].value, data.message);
});

test("确认框打开期间收到新评审，旧的全选状态不能提交", async () => {
  const ui = page("", storage()), b = ui.boxes;
  for (const box of await enter(ui)) box.check();
  ui.reply(data);
  await b["review-commit"].click();
  b["commit-tests"].check();
  assert.ok(!b["commit-ok"].disabled);
  ui.reply({ ...data, version: "next" });
  ui.reply(content);
  const task = { ...ui.task, status: "approve", approve_manifest: "changed" };
  ui.renderState({ tasks: [task], in_flight: task });
  await tick();
  assert.ok(b["commit-ok"].disabled && b["review-commit"].disabled);
  assert.equal(b["review-progress"]["aria-valuenow"], 0);
  b["commit-ok"].click();
  assert.ok(ui.calls.every(([method]) => method === "GET"));
});

test("同一清单恢复已审查，版本变化清空，存储异常时仍能勾选", async () => {
  const store = storage();
  const [first] = await enter(page("", store));
  first.check();
  const ui = page("", store);
  assert.ok((await enter(ui))[0].checked);
  const boxes = await enter(ui, { ...data, version: "def" });
  assert.ok(boxes.every((b) => !b.checked));
  assert.ok(ui.boxes["review-commit"].disabled);
  const fail = () => { throw Error("存储已禁用"); };
  const blocked = page("", { getItem: fail, setItem: fail });
  for (const b of await enter(blocked)) b.check();
  assert.ok(!blocked.boxes["review-commit"].disabled);
});

test("路径、结论、提示、提交说明及内容按纯文本显示，行号、截断和二进制可区分", async () => {
  const ui = page(), b = ui.boxes;
  await enter(ui, { ...data, problems: [payload] }, { ...content, truncated: true });
  assert.match(b["review-meta"].textContent, /Codex.*Claude/);
  for (const id of ["review-title", "review-summary", "review-problems", "review-message", "review-files", "diff-path", "diff-lines"]) {
    assert.ok(b[id].textContent.includes(payload), id);
    assert.equal(find(b[id], "IMG").length, 0);
  }
  assert.match(b["diff-notice"].textContent, /截断/);
  const rows = b["diff-lines"].children;
  assert.deepEqual(Array.from(rows, (row) => row.className), ["diff-row hunk", "diff-row del", "diff-row add"]);
  assert.deepEqual(Array.from(rows[2].children, ui.text), ["", "1", "+", payload]);
  ui.reply({ binary: true, lines: [] });
  await ui.buttons(b["review-files"])[1].click();
  assert.match(b["diff-notice"].textContent, /二进制/);
  assert.equal(b["diff-lines"].textContent, "");
});

test("离开后忽略过期结果，状态错误和空清单都不允许提交", async () => {
  const ui = page(), b = ui.boxes;
  ui.reply(data);
  ui.navigate("#review/7");
  ui.navigate("#");
  await tick();
  assert.equal(ui.calls.length, 1);
  ui.reply({ detail: "任务已打回" }, 409);
  ui.navigate("#review/7");
  await tick();
  assert.equal(b["task-error"].textContent, "任务已打回");
  assert.ok(b["review-commit"].disabled);
  ui.reply({ ...data, files: [] });
  ui.navigate("#review/T-007");
  await tick();
  assert.ok(b["review-commit"].disabled);
});

test("标记已审查并前进，J/K 导航，输入时不触发，长评审可展开", async () => {
  const ui = page(), b = ui.boxes, summary = payload.repeat(10);
  const checks = await enter(ui, { ...data, summary });
  const key = (k, tag) => ui.run('window.onkeydown({key:"' + k + '",target:{tagName:"' + tag + '"},preventDefault(){}})');
  assert.ok(b["review-preview"].textContent.length < summary.length);
  assert.ok(b["review-summary"].textContent.includes(summary));
  for (const tag of ["INPUT", "TEXTAREA", "SELECT"]) key("j", tag);
  assert.equal(ui.calls.length, 2);
  ui.reply(content);
  await b["review-next"].click();
  assert.ok(checks[0].checked && !checks[1].checked);
  assert.equal(b["diff-path"].textContent, data.files[1].path);
  ui.reply(content);
  await key("K", "DIV");
  assert.equal(b["diff-path"].textContent, data.files[0].path);
  ui.reply(content);
  await key("j", "DIV");
  assert.equal(b["diff-path"].textContent, data.files[1].path);
  b["review-next"].click();
  assert.equal(b["review-progress"]["aria-valuenow"], 2);
});

test("有任务目录时可以切换全部改动和这一轮，各自请求、各记勾选；没有时不显示", async () => {
  const ui = page("", storage()), b = ui.boxes, scopes = () => ui.buttons(b["review-scope"]);
  await enter(ui);
  assert.equal(scopes().length, 0);
  const file = encodeURIComponent(data.files[0].path);
  (await enter(ui, { ...data, scope: "all" }))[0].check();
  assert.deepEqual(scopes().map((x) => [ui.text(x), x["aria-pressed"]]), [["全部改动", "true"], ["这一轮", "false"]]);
  assert.deepEqual(ui.calls.slice(-2).map((c) => c[1]), ["/api/tasks/7/diff", "/api/tasks/7/diff/file?path=" + file]);
  const before = ui.calls.length;
  await scopes()[0].click();  // 已经选中的不重新读取
  assert.equal(ui.calls.length, before);
  const now = { ...data, scope: "round", version: "now" };
  ui.reply(now);
  ui.reply(content);
  await scopes()[1].click();
  await tick();
  assert.deepEqual(ui.calls.slice(before).map((c) => c[1]), ["/api/tasks/7/diff?scope=round", `/api/tasks/7/diff/file?path=${file}&scope=round`]);
  assert.deepEqual(scopes().map((x) => x["aria-pressed"]), ["false", "true"]);
  assert.ok(find(b["review-files"], "INPUT").every((x) => !x.checked) && b["review-commit"].disabled);
  // 任务有更新时重新读取，仍是选中的范围
  ui.reply(now);
  ui.reply(content);
  const task = { ...ui.task, status: "approve", approve_manifest: "changed" };
  ui.renderState({ tasks: [task], in_flight: task });
  await tick();
  assert.equal(ui.calls.at(-2)[1], "/api/tasks/7/diff?scope=round");
});

// ---------- V6 审查页（T-078） ----------

const walk = (node, match) => typeof node === "string" ? [] : (match(node) ? [node] : []).concat(Array.from(node.children).flatMap((n) => walk(n, match)));
const has = (node, name) => walk(node, (n) => String(n.className || n.class || "").split(" ").includes(name));
const rounds = [["human", "create", null, "todo"], ["claude", "claim", "todo", "doing"], ["claude", "submit", "doing", "review"], ["codex", "claim", "review", "reviewing"],
  ["codex", "review_fail", "reviewing", "todo"], ["claude", "claim", "todo", "doing"], ["claude", "submit", "doing", "review"], ["codex", "claim", "review", "reviewing"],
  ["codex", "review_pass", "reviewing", "approve"]].map(([actor, action, from_status, to_status], i) =>
    ({ id: i + 1, actor, action, from_status, to_status, created_at: new Date(Date.parse("2026-01-01T09:00:00Z") + i * 600e3).toISOString() }));

test("页头放完整接力线：每段写名称、轮次、用时和开始时间，和右栏用同一份事件；没读到时写明，不画半条", async () => {
  const ui = page(), b = ui.boxes, relay = b["review-relay"];
  await enter(ui);
  assert.equal(ui.text(relay), "正在读取接力线…");
  ui.run('D = null; ERR.detail = "任务库忙"; render()');
  assert.equal(ui.text(relay), "读不到接力线：任务库忙");
  ui.run(`ERR.detail = ""; D = ${JSON.stringify({ task: { id: 7 }, events: rounds, notes: [] })}; render()`);
  assert.equal(has(relay, "relay")[0].className, "relay full");
  assert.deepEqual(has(relay, "step-name").map(ui.text),
    ["创建", "首次实现 10 分", "第 1 轮打回 10 分", "返工 10 分", "第 2 轮通过 10 分", "等你确认"]);
  assert.equal(has(relay, "step-time").length, 6);
  for (const time of has(relay, "step-time")) assert.match(ui.text(time), /\d\d:\d\d$/);
  assert.deepEqual(has(relay, "hit").map((n) => n.title), has(b.task, "hit").map((n) => n.title));  // 复用右栏那条线的分步和读法
  // 全量测试开始后跟着变，不用重新打开页面
  const calls = ui.calls.length;
  ui.run(`A = { running: { task: "T-007", role: "test", agent: "nexus", round: 2, since: "${rounds[8].created_at}" } }; render()`);
  assert.ok(has(relay, "step-name").map(ui.text).includes("全量测试"));
  assert.equal(ui.calls.length, calls);
});

test("完整接力线每段的宽度按文字分，1280px 下各档字号都不重叠不截断；放得下就全写，放不下才省略较早的几段", () => {
  const ui = page(), wide = (s) => [...s].reduce((n, c) => n + (c > "ÿ" ? 12 : 7), 0);
  const events = rounds.slice(0, 5).concat([5, 9].flatMap((id) => rounds.slice(5, 9).map((e, i) => ({ ...e, ...(id === 5 && i === 3 ? { action: "review_fail", to_status: "todo" } : {}),
    id: id + i + 1, created_at: new Date(Date.parse("2026-01-01T09:00:00Z") + (id + i) * 600e3).toISOString() }))));
  for (const size of [14, 16, 18]) for (const list of [rounds, events]) {
    ui.root.dataset.size = String(size);
    const line = ui.run(`A = { tests: { "T-007": { at: "2026-01-01T12:00:00Z", seconds: 120 } } };
      relayLine(trailSteps(${JSON.stringify(list)}, { key: "T-007", status: "approve" }), "full", "", REVIEW_WIDTH)`);
    const scale = size / 14, track = 1200 - 20 - 72 * scale, names = has(line, "step-name");
    const hidden = has(line, "hit").length - names.length;
    if (list === rounds || size === 14) assert.equal(hidden, 0, `${size}`);  // 默认字号下，三轮评审加全量测试共 10 段也全写
    else assert.ok(hidden > 0 && ui.text(names[0]) === "创建" && /等你确认/.test(ui.text(names.at(-1))));
    for (const node of names) {
      const [, left, width] = /left:([\d.]+)%;width:([\d.]+)%/.exec(node.style);
      assert.ok(Number(left) + Number(width) <= 100.01);
      assert.ok(wide(ui.text(node)) * scale <= width / 100 * track, `${size} ${ui.text(node)}`);
    }
  }
  delete ui.root.dataset.size;
});

test("文件名在前、目录在后，悬停和读屏是完整路径；每行仍有勾选、A/M/D、增删行数和二进制", async () => {
  const ui = page(), b = ui.boxes;
  const files = [{ path: "nexus/static/v5.html", status: "修改", added: 12, removed: 3 }, { path: "README.md", status: "删除", added: 0, removed: 9 }, { path: "docs/a.png", status: "新增", added: 0, removed: 0, binary: true }];
  await enter(ui, { ...data, files });
  const rows = Array.from(b["review-files"].children);
  assert.deepEqual(rows.map((r) => [has(r, "name"), has(r, "dir"), has(r, "count")].map(([n]) => ui.text(n))),
    [["v5.html", "nexus/static/", "M+12 −3"], ["README.md", "项目根目录", "D+0 −9"], ["a.png", "docs/", "A二进制"]]);
  assert.deepEqual(rows.map((r) => [find(r, "BUTTON")[0].title, find(r, "INPUT")[0]["aria-label"]]), files.map((f) => [f.path, "已审查 " + f.path]));
  assert.deepEqual(rows.map((r) => find(r, "BUTTON")[0]["aria-pressed"]), ["true", "false", "false"]);
  // J、K 按键直接写在差异区上方
  assert.match(html, /<div class="diff-head">[^\n]*<kbd>K<\/kbd><span>上一个<\/span><kbd>J<\/kbd><span>下一个<\/span>/);
});

test("进度每个文件一格；没看完时提交停用并写明还差几个，和测试原因一起写", async () => {
  const ui = page(), b = ui.boxes, submit = b["review-commit"];
  const ticks = () => Array.from(b["review-progress"].children, (i) => i.className);
  const [first, second] = await enter(ui);
  assert.deepEqual(ticks(), ["", ""]);
  assert.ok(submit.disabled);
  assert.equal(ui.text(b["review-tests"]), "还差 2 个文件没有标记已审查");
  second.check();
  assert.deepEqual(ticks(), ["", "on"]);
  assert.deepEqual([b["review-progress"]["aria-valuenow"], b["review-progress"]["aria-valuemax"]], [1, 2]);
  assert.equal(ui.text(b["review-tests"]), "还差 1 个文件没有标记已审查");
  assert.equal(submit.title, "还差 1 个文件没有标记已审查");
  ui.show("approve", { owner: true, tasks: {}, tests: { "T-007": null } });
  assert.match(ui.text(b["review-tests"]), /^还差 1 个文件没有标记已审查；全量测试还没有通过/);
  ui.show("approve", { owner: true, tasks: {}, tests: { "T-007": { at: rounds[8].created_at, seconds: 61, passed: 9 } } });
  assert.match(ui.text(b["review-passed"]), /全量测试通过：9 个通过/);
  first.check();
  assert.ok(!submit.disabled);
  assert.equal(ui.text(b["review-tests"]) + submit.title, "");
});

test("阻塞和打回在提交按钮旁、用虚线隔开；先填原因，成功后转到这个任务，失败留在原页", async () => {
  assert.match(html, /<span class="halts"><button class="btn danger"[^>]*id="review-block" disabled>阻塞<\/button><button class="btn danger"[^>]*id="review-reject" disabled>打回<\/button><\/span><button class="btn primary"[^>]*id="review-commit"/);
  assert.match(styles(html), /\.review-acts \.halts \{[^}]*border-right: 1px dashed/);
  for (const action of ["block", "reject"]) {
    const ui = page(), b = ui.boxes;
    await enter(ui);
    b["review-" + action].click();
    assert.ok(b["reason-dialog"].open);
    assert.equal(ui.calls.length, 2);
    b["reason-text"].value = "缺测试";
    ui.reply({ detail: "任务已变化" }, 409);
    await b["reason-ok"].click();
    assert.match(b["reason-error"].textContent, /任务已变化/);
    assert.equal(ui.location.hash, "#review/T-007");
    ui.reply();
    await b["reason-ok"].click();
    assert.deepEqual(ui.calls.at(-1), ["POST", `/api/tasks/7/${action}`, { reason: "缺测试" }]);
    assert.equal(ui.location.hash, "#tasks/T-007");
  }
});

test("无法审查时只留原因和返回，再次能审查时恢复", async () => {
  const ui = page(), b = ui.boxes;
  ui.reply({ detail: "只有待人工确认的任务可以审查改动" }, 409);
  ui.navigate("#review/7");
  await tick();
  assert.equal(b["review-title"].textContent, "无法审查改动");
  assert.ok(b["review-body"].hidden && b["review-footer"].hidden && b["review-reject"].disabled);
  await enter(ui);
  assert.ok(!b["review-body"].hidden && !b["review-footer"].hidden && !b["review-reject"].disabled);
});

test("差异只在自己的框里横向滚动，页面和文件列表不横向滚动", () => {
  const css = styles(html);
  assert.match(css, /#review-view:not\(\[hidden\]\) \{[^}]*grid-template-columns: minmax\(0, 1fr\);[^}]*overflow: hidden auto/);
  assert.match(css, /\.review-body \{[^}]*grid-template-columns: 328px minmax\(0, 1fr\)/);
  assert.match(css, /\.diff-panel \{[^}]*min-width: 0; min-height: 0/);
  assert.match(css, /#diff-lines \{ flex: 1; min-height: 0; overflow: auto/);
  assert.match(css, /\.diff-row \{[^}]*white-space: pre; width: max-content; min-width: 100%/);
  assert.match(css, /#review-message \{ min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap/);
});

test("功能对照表 V 开头的功能都还在", () => {
  const rows = {
    V01: /\$\("review-title"\)\.textContent = `\$\{key\}/, V02: /href="#tasks\/flight">← 返回在途任务</, V03: /实现方 \$\{authors[^`]*评审方 \$\{/, V04: /<details id="review-conclusion">/,
    V05: /id="review-problems" role="alert"/, V06: /新增: "A", 修改: "M", 删除: "D"[\s\S]*"二进制"[\s\S]*class: "plus"[\s\S]*class: "minus"/, V07: /"aria-label": `已审查 \$\{f\.path\}`/, V08: /onclick: \(\) => select\(i\)/,
    V09: /id="diff-lines" tabindex="0"/, V10: /settingText\(line\.old \?\? ""\), settingText\(line\.new \?\? ""\)/, V11: /二进制文件，不展示内容[\s\S]*内容已截断[\s\S]*没有可显示的文本改动[\s\S]*读取改动失败：/,
    V12: /id="review-next" disabled>标记已审查，看下一个</, V13: /key !== "j" && key !== "k"/, V14: /人工审查进度 \$\{/, V15: /nexus:v5:review:/, V16: /<code id="review-message">/, V17: /id="review-commit" disabled>提交并完成</,
    V18: /id="review-tests" role="status"/, V19: /"无法审查改动"/,
  };
  for (const [id, re] of Object.entries(rows)) assert.match(html, re, id);
});

test("详情页签、提交号、分工、操作和退回原因来自任务详情", async () => {
  const ui = page(), b = ui.boxes;
  const events = [["claim","review","reviewing"], ["review_fail","reviewing","todo"], ["test_fail","approve","todo"],
    ["handoff","doing","todo","交接说明"]].map(([action,from_status,to_status,detail], i) =>
      ({ action, from_status, to_status, detail, actor: i === 2 ? "nexus" : "claude", created_at: "2026-01-0" + (i+1) }));
  ui.reply({ task: { ...ui.task, status: "done", implementers: "codex", base_commit: "aaa", done_commit: "bbb", spec: "需求" },
    notes: ["需修改", "断言失败"].map(body => ({ kind:"finding",body })), events, packet:"原文" });
  await ui.click("查看交接包");
  assert.match(b["d-meta"].textContent, /已完成.*Codex.*Claude.*aaa.*bbb/);
  assert.match(ui.text(b["d-actions"]), /复制指令/);
  for (const [i, id] of ["spec","notes","events","packet"].entries()) {
    ui.buttons(b["d-tabs"])[i].click();
    assert.ok(!b["d-"+id].hidden);
    assert.equal(b["d-spec"].hidden, i !== 0);
  }
  // 竖向接力线（T-077）：每步写谁、做了什么、一句说明，状态变化和事件名放第三行
  assert.match(ui.text(b["d-events"]), new RegExp(["Claude 第 1 轮打回.*需修改待评审 → 评审中 → 待领取 · claim、review_fail",
    "RelayTern 运行全量测试，失败，退回返工.*断言失败待人工确认 → 待领取 · test_fail", "Claude 首次实现中交还.*交接说明实现中 → 待领取 · handoff$"].join(".*")));
});
