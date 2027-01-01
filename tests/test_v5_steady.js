// node --test tests/test_v5_steady.js
// T-087：收到更新时不打断操作（焦点、正在用的下拉框、没变的节点），右栏直接显示两条额度。
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { html, page, styles } = require("./v5_dom");

const copy = (data) => JSON.parse(JSON.stringify(data));  // 每次读接口拿到的都是新对象
const all = (node, match) => typeof node === "string" ? [] : [...(match(node) ? [node] : []), ...Array.from(node.children).flatMap((n) => all(n, match))];
const at = Date.now() / 1000, reset = "2030-02-09T12:30:00Z";
const REGIONS = ["task-view", "task-sidebar", "workspace", "execution"];

const task = (id, status, attrs) => ({ id, key: "T-00" + id, title: "任务" + id, status, ...attrs });
const assignment = { implementer: "codex", reviewer: "auto", can_implement: true, can_review: true, auto_start: true };

function board(hash = "") {
  const ui = page(hash, undefined, false), b = ui.boxes;
  const data = {
    tasks: [task(1, "todo"), task(2, "todo"), task(3, "blocked"), task(4, "done")],
    auto: { owner: true, enabled: true, max_rounds: 3, tasks: { "T-004": { done: true, rounds: 1, logs: ["1-codex.log"] } }, starts: { "T-001": "codex", "T-002": null },
      assignments: { "T-001": { ...assignment }, "T-002": { ...assignment } }, usage: { codex: { at, windows: { "5h": { remaining: 60, reset }, weekly: { remaining: 40, reset } } } } },
    push: ui.push, agents: [{ name: "claude" }, { name: "codex" }, { name: "agy" }],
  };
  function show() {
    const flight = data.tasks.find((t) => ["doing", "review", "reviewing", "approve"].includes(t.status)) || null;
    ui.renderState(copy({ project_name: "cgm", tasks: data.tasks, in_flight: flight, agents: data.agents }), data.auto && copy(data.auto), copy(data.push));
  }
  const row = (key) => all(b["task-groups"], (n) => n.tagName === "ARTICLE" && n["data-key"] === key)[0];
  const button = (box, label) => ui.buttons(box).find((x) => ui.text(x) === label);
  const select = (key, title) => all(row(key), (n) => n.tagName === "SELECT" && n["aria-label"] === `${key} ${title}`)[0];
  const claim = (id, owner = "codex") => {  // 任务被领取：接口随后返回的样子
    Object.assign(data.tasks[id - 1], { status: "doing", owner, implementers: owner });
    data.auto.assignments["T-00" + id].can_implement = false;
  };
  function open(key, title) {  // 按下鼠标打开下拉框
    const box = select(key, title);
    box.onpointerdown({});
    box.focus();
    assert.equal(ui.focused(), box);
    return box;
  }
  show();
  return { ...ui, b, data, show, row, button, select, claim, open };
}

test("任务页：刷新后焦点仍在同一个任务的同一个控件上，前面多了任务、文字变了也一样", () => {
  const ui = board("#tasks/todo"), { data } = ui;
  const copyBtn = ui.button(ui.row("T-002"), "复制指令"), line = ui.row("T-002");
  copyBtn.focus();
  data.tasks.unshift(task(9, "todo"));
  data.tasks.find((t) => t.id === 2).title = "改了标题";
  ui.show();
  assert.equal(ui.focused(), copyBtn);
  assert.equal(ui.row("T-002"), line);
  assert.match(ui.text(line), /改了标题/);
  data.tasks.reverse();  // 顺序倒过来：焦点所在的行不动，挪别的行
  ui.changes();
  ui.show();
  assert.equal(ui.focused(), copyBtn);
  assert.deepEqual(all(ui.b["task-groups"], (n) => n.tagName === "ARTICLE").map((n) => n["data-key"]), ["T-002", "T-001", "T-009"]);
  // 按钮上的处理函数也换成了新数据的
  ui.reply({ task: data.tasks[0], notes: [], events: [] });
  ui.buttons(ui.row("T-002")).find((x) => x["data-key"] === "title").click();
  assert.equal(ui.calls.at(-1)[1], "/api/tasks/2");
});

test("任务页：任务换了分组，焦点跟到新的位置；控件没有了落到任务页，不跳到别的任务上", () => {
  const ui = board("#tasks"), { data } = ui;
  for (const label of ["在途 0", "待领取 2"]) ui.button(ui.b["task-groups"], label).click();
  ui.button(ui.row("T-001"), "复制指令").focus();
  ui.claim(1);
  ui.show();
  assert.equal(ui.focused(), ui.button(ui.row("T-001"), "复制指令"));
  assert.match(ui.text(ui.row("T-001")), /实现中/);
  ui.button(ui.row("T-001"), "释放").focus();
  Object.assign(data.tasks[0], { status: "review", owner: null });
  ui.show();
  assert.equal(ui.focused(), ui.b["task-view"]);
  assert.match(html, /id="task-view" tabindex="-1"/);
});

test("左栏：会话、项目和任务分类刷新后焦点不变；会话被删除后落到左栏", async () => {
  const ui = board(), { b } = ui;
  const chat = { project: "cgm", group: "main", main: "main", members: [], groups: [
    { kind: "project", id: "main" }, { kind: "project", id: "p-1", name: "一" }, { kind: "project", id: "p-2", name: "二" }] };
  const load = async () => { ui.reply(copy(chat)); await ui.loadChat("main"); };
  await load();
  const second = ui.button(b.sessions, "二"), head = ui.buttons(b["workspace-groups"]).find((x) => x["aria-controls"] === "sessions");
  second.focus();
  chat.groups.splice(1, 1);
  await load();
  assert.equal(ui.focused(), second);
  assert.equal(ui.text(b.sessions), "项目群（main）二×");
  chat.groups.pop();
  await load();
  assert.equal(ui.focused(), b.workspace);
  head.focus();
  ui.show();
  assert.equal(ui.focused(), head);
  assert.equal(ui.text(head), "会话 1");
  head.click();
  assert.ok(b.sessions.hidden);
  ui.show();
  assert.ok(b.sessions.hidden);
  ui.buttons(b["workspace-groups"])[0].click();
  const hub = { hub: { name: "cgm" }, projects: [{ name: "shop", status: "running", label: "运行中" }] };
  ui.run(`H = ${JSON.stringify(hub)}; keepFocus(renderLeft)`);
  const shop = b["hub-list"].children[1];
  shop.focus();
  ui.run(`H = ${JSON.stringify({ ...hub, projects: [{ name: "abc", status: "running", label: "运行中" }, ...hub.projects] })}; keepFocus(renderLeft)`);
  assert.equal(ui.focused(), shop);
  assert.match(ui.text(shop), /shop/);

  const tasks = board("#tasks"), link = tasks.b["task-nav"].children[2];
  link.focus();
  tasks.data.tasks.push(task(5, "todo"));
  tasks.show();
  assert.equal(tasks.focused(), link);
  assert.equal(tasks.text(link), "待领取3");
});

test("右栏：操作按钮、额度详情刷新后焦点不变；按钮没有了、停用了或换了任务时落到右栏", () => {
  const ui = board(), { b, data } = ui;
  ui.claim(1);
  ui.show();
  const packet = ui.button(b["task-actions"], "查看交接包");
  packet.focus();
  Object.assign(data.tasks[0], { status: "approve", owner: null });
  ui.show();
  assert.equal(ui.text(ui.focused()), "查看交接包");
  assert.ok(ui.button(b["task-actions"], "提交并完成"));
  const [summary] = all(b.agents.children[1], (n) => n.tagName === "SUMMARY");
  summary.focus();
  data.auto.usage.codex.windows["5h"].remaining = 10;
  ui.show();
  assert.equal(ui.focused(), summary);
  b["push-btn"].focus();
  data.push.ahead = 0;
  ui.show();
  assert.equal(ui.focused(), b.execution);
  // 任务换成另一个：同名的「阻塞」是另一个任务的，焦点不跟过去
  ui.button(b["task-actions"], "阻塞").focus();
  data.tasks[0].status = "done";
  ui.claim(2);
  ui.show();
  assert.ok(ui.button(b["task-actions"], "阻塞"));
  assert.equal(ui.focused(), b.execution);
});

test("焦点不在这三栏里时，刷新不抢焦点", () => {
  const ui = board(), body = ui.focused();
  ui.show();
  assert.equal(ui.focused(), body);
  ui.b["quota-bar"].focus();
  ui.show();
  assert.equal(ui.focused(), ui.b["quota-bar"]);
});

test("下拉框正在使用时收到更新：它所在的行不变，别的行照常更新；用完再补上", async () => {
  for (const leave of ["blur", "Escape", "Tab 走开"]) {
    const ui = board("#tasks/todo"), { data } = ui, box = ui.open("T-001", "实现者"), line = ui.row("T-001"), before = ui.text(line);
    data.tasks[0].title = "新标题一";
    data.tasks[1].title = "新标题二";
    data.tasks.unshift(task(8, "todo"));
    data.auto.assignments["T-001"].reviewer = "claude";
    ui.changes();
    ui.show();
    ui.show();
    assert.ok(box.isConnected);
    assert.equal(ui.focused(), box);
    assert.equal(ui.row("T-001"), line);
    assert.equal(ui.text(line), before);
    assert.match(ui.text(ui.row("T-002")), /新标题二/);
    assert.ok(ui.row("T-008"));
    if (leave === "Escape") box.onkeydown({ key: "Escape" });
    else if (leave === "blur") box.blur();
    else ui.button(ui.row("T-002"), "复制指令").focus();
    await ui.elapse(0);
    assert.match(ui.text(ui.row("T-001")), /新标题一/, leave);
    assert.equal(ui.select("T-001", "评审者").value, "claude");
    if (leave === "Escape") assert.equal(ui.focused(), box);
  }
});

test("下拉框已经收起但没有选（浏览器认得 :open）：下一次更新照常更新这一行，焦点不变", () => {
  const ui = board("#tasks/todo"), box = ui.open("T-001", "实现者");
  box.matches = () => false;
  ui.data.tasks[0].title = "新标题";
  ui.show();
  assert.match(ui.text(ui.row("T-001")), /新标题/);
  assert.equal(ui.focused(), box);
});

test("正在选实现者时任务被领取：马上更新这一行并写明原因，焦点落到任务页，不提交过期的选择", async () => {
  const ui = board("#tasks"), { b } = ui;
  for (const label of ["在途 0", "待领取 2"]) ui.button(b["task-groups"], label).click();
  const box = ui.open("T-001", "实现者");
  ui.claim(1);
  ui.show();
  assert.ok(!box.isConnected);
  assert.equal(ui.select("T-001", "实现者"), undefined);
  const why = /T-001 已被 Codex 领取，不能再改实现者，刚才的选择没有提交/;
  assert.match(ui.text(ui.row("T-001")), why);
  assert.match(b.toast.textContent, why);
  assert.equal(ui.focused(), b["task-view"]);
  box.value = "claude";
  await box.onchange();  // 旧下拉框晚到的选择
  assert.deepEqual(ui.calls, []);
  ui.show();
  assert.match(ui.text(ui.row("T-001")), why);  // 原因留着，不会一闪而过
  Object.assign(ui.data.tasks[0], { status: "todo", owner: null, implementers: "" });
  ui.data.auto.assignments["T-001"].can_implement = true;
  ui.show();
  assert.doesNotMatch(ui.text(ui.row("T-001")), /不能再改/);
  assert.ok(ui.select("T-001", "实现者"));
});

test("不能改的几种原因分别写明；数据读不到时也不提交", async () => {
  for (const [change, why] of [
    [({ auto }) => { auto.running = { task: "T-001", agent: "codex", role: "first" }; }, /T-001 已调起 Codex/],
    [({ auto }) => { auto.owner = false; }, /另一个看板实例正在负责自动流转/],
    [(data) => { data.auto = null; }, /读不到 T-001 的最新状态/],
    [({ tasks, auto }) => { tasks[0].status = "blocked"; auto.assignments["T-001"].can_implement = false; }, /T-001 现在是「已阻塞」/],
  ]) {
    const ui = board("#tasks/T-001"), box = ui.open("T-001", "实现者");
    change(ui.data);
    ui.show();
    assert.match(ui.text(ui.row("T-001")), why);
    assert.match(ui.b.toast.textContent, why);
    assert.equal(ui.focused(), ui.b["task-view"]);
    box.value = "claude";
    await box.onchange();
    assert.deepEqual(ui.calls, []);
  }
});

test("正在选评审者时任务被领取：评审者还能改，下拉框留着，选好按最新数据提交", async () => {
  const ui = board("#tasks/todo"), box = ui.open("T-001", "评审者"), line = ui.row("T-001");
  ui.claim(1);
  ui.show();
  assert.equal(ui.row("T-001"), line);
  assert.equal(ui.focused(), box);
  box.value = "codex";  // 刚领取的实现者不能再选成评审者
  await box.onchange();
  assert.deepEqual(ui.calls, []);
  assert.match(ui.b.toast.textContent, /评审者不能选 Codex/);
  const again = board("#tasks/todo"), pick = again.open("T-001", "评审者");
  again.claim(1);
  again.show();
  pick.value = "claude";
  again.reply();
  await pick.onchange();
  assert.deepEqual(again.calls, [["POST", "/api/auto/tasks/T-001/start", { reviewer: "claude" }]]);
  await again.elapse(0);
  assert.equal(again.row("T-001"), undefined);  // 用完以后挪到「在途」，这一页不再列出
});

test("数据相同的两次刷新不改动任务页、左栏和右栏的任何节点；连接状态也不重复朗读", async () => {
  for (const hash of ["", "#tasks", "#tasks/done", "#tasks/T-001"]) {
    const ui = board(hash);
    ui.claim(2);
    ui.reply({ project: "cgm", group: "main", members: [{ name: "Claude", command: [] }], groups: [{ kind: "project", id: "main" }, { kind: "project", id: "p-1", name: "一" }] });
    await ui.loadChat("");
    ui.run('TRAILS = { "T-004": [{ id: 1, actor: "codex", from_status: "todo", to_status: "doing", created_at: "2026-01-01T09:00:00Z" }] }');
    ui.show();
    const nodes = all(ui.b["task-groups"], (n) => n.tagName === "ARTICLE");
    assert.ok(ui.changes(...REGIONS).length);
    ui.show();
    assert.deepEqual(ui.changes(...REGIONS), [], hash);
    assert.deepEqual(all(ui.b["task-groups"], (n) => n.tagName === "ARTICLE").every((n, i) => n === nodes[i]), true);
  }
  const ui = page();
  ui.run("setConn(true)");
  ui.changes();
  ui.run("setConn(true)");
  assert.deepEqual(ui.changes("pill-conn"), []);
});

test("按接口顺序刷新两次：请求和以前一样，数据相同时列表节点不变", async () => {
  const ui = board("#tasks/todo"), { data } = ui, state = { project_name: "cgm", tasks: data.tasks, in_flight: null, agents: data.agents };
  const serve = async () => {
    for (const x of [state, data.auto, data.push, {}]) ui.reply(copy(x));
    await ui.refreshPage();
  };
  await serve();
  const line = ui.row("T-001");
  ui.changes();
  ui.calls.length = 0;
  await serve();
  assert.deepEqual(ui.calls.map((c) => c[1]), ["/api/state", "/api/auto/state", "/api/push/status", "/api/trails"]);
  assert.deepEqual(ui.changes(...REGIONS), []);
  assert.equal(ui.row("T-001"), line);
});

// ---------- 右栏的额度 ----------
function lines(ui, i = 1) {  // 第 i 家的两条额度：[进度条的样子, 填了多少, 剩余, 说明]
  const [box] = all(ui.b.agents.children[i], (n) => n.className === "quota-lines"), kids = Array.from(box.children);
  return [0, 4].map((k) => {
    const [label, meter, value, note] = kids.slice(k, k + 4);
    assert.equal(ui.text(label), k ? "每周" : "5 小时");
    assert.equal(meter["aria-hidden"], "true");  // 读屏读旁边的文字，不重复读进度条
    return [meter.className, meter.children[0].style.width, ui.text(value), ui.text(note), value.className];
  });
}
function quota(row) {
  const ui = board();
  ui.data.auto.usage = { codex: row };
  ui.show();
  return ui;
}
const when = (ui) => ui.run(`fmtShortTime("${reset}")`) + " 重置";

test("额度正常：进度条、剩余和重置时间直接写在右栏，不在折叠里", () => {
  const ui = quota({ at, windows: { "5h": { remaining: 63.4, reset }, weekly: { remaining: 20 } } });
  assert.deepEqual(lines(ui), [["meter ok", "63.4%", "63%", when(ui), ""], ["meter ok", "20%", "20%", "重置时间未知", ""]]);
  const [fold] = all(ui.b.agents.children[1], (n) => n.tagName === "DETAILS");
  assert.equal(all(fold, (n) => n.className === "quota-lines").length, 0);
  assert.equal(all(ui.b.agents.children[1], (n) => n.className === "quota-note").length, 0);
});

test("额度低于 20%：警告色，另外写「偏低」或「已用完」，进度条是斜纹", () => {
  const ui = quota({ at, windows: { "5h": { remaining: 19.7, reset }, weekly: { remaining: 0, reset } } });
  assert.deepEqual(lines(ui), [["meter low", "19.7%", "19%", "偏低 · " + when(ui), "usage-low"], ["meter low", "0%", "0%", "已用完 · " + when(ui), "usage-empty"]]);
  const css = styles(html);
  assert.match(css, /\.usage-low \{ color: var\(--warning\)/);
  assert.match(css, /\.meter\.low i \{ background: repeating-linear-gradient\(/);
  assert.match(css, /\.meter \{ height: 6px; border: 1px solid/);
});

test("额度未知：虚线空框，写「未知」；点开看原因", () => {
  assert.deepEqual(lines(quota(undefined)), [["meter unknown", "0%", "未知", "", ""], ["meter unknown", "0%", "未知", "", ""]]);
  const ui = quota({ at, windows: { "5h": { error: "usedPercent 缺失或无效" }, weekly: { remaining: 93, reset } } });
  assert.deepEqual(lines(ui).map((x) => x[0]), ["meter unknown", "meter ok"]);
  assert.match(ui.text(ui.b.agents.children[1]), /5 小时 未知（usedPercent 缺失或无效）/);
  assert.match(styles(html), /\.meter\.unknown \{ border-style: dashed; \}/);
});

test("额度查询失败：没有旧数字写「查询失败」，有旧数字照常显示；两种都写明原因", () => {
  const ui = quota({ error: "命令失败" });
  assert.deepEqual(lines(ui), Array(2).fill(["meter failed", "0%", "查询失败", "", "usage-low"]));
  const note = (x) => x.text(all(x.b.agents.children[1], (n) => n.className === "quota-note")[0]);
  assert.equal(note(ui), "本次查询失败：命令失败");
  const old = quota({ at, error: "查询超时", windows: { "5h": { remaining: 42, reset }, weekly: { remaining: 60, reset } } });
  assert.deepEqual(lines(old).map((x) => x[2]), ["42%", "60%"]);
  assert.match(note(old), /^本次查询失败：查询超时。显示 .+ 的数字$/);
  const none = board();
  none.run('ERR.auto = "后台停了"');
  none.data.auto = null;
  none.show();
  assert.deepEqual(lines(none).map((x) => x[0]), ["meter failed", "meter failed"]);
  assert.equal(note(none), "读不到额度：后台停了");
});

test("额度已重置：空的实线框，写「已重置，等待更新」，不显示旧数字", () => {
  const ui = quota({ at, windows: { "5h": { reset, expired: true }, weekly: { remaining: 70, reset } } });
  assert.deepEqual(lines(ui)[0], ["meter expired", "0%", "已重置", "等待更新", ""]);
  assert.equal(lines(ui)[1][2], "70%");
});

test("其他模型组和数据时间点开看；展开以后刷新仍是展开的", () => {
  const ui = board(), group = { "Claude and GPT models": { "5h": { remaining: 88, reset }, weekly: { remaining: 77, reset } } };
  ui.data.auto.usage = { agy: { at, windows: { "5h": { remaining: 50, reset }, weekly: { remaining: 60, reset } }, others: group } };
  ui.show();
  const [fold] = all(ui.b.agents.children[2], (n) => n.tagName === "DETAILS");
  assert.match(ui.text(fold), /^数据时间和其他模型组数据时间 .+Gemini Models.*Claude and GPT models.*88%.*77%/);
  fold.open = true;
  fold.ontoggle();
  ui.data.auto.usage.agy.windows["5h"].remaining = 49;
  ui.show();
  assert.equal(all(ui.b.agents.children[2], (n) => n.tagName === "DETAILS")[0], fold);
  assert.ok(fold.open);
});

test("右栏最窄 300px、字号 18 时额度不溢出：不换行的几列加上最窄的进度条仍放得下，其余会换行", () => {
  const css = styles(html), ui = board();
  const [, bar, gap] = css.match(/\.quota-lines \{ display: grid; grid-template-columns: auto minmax\((\d+)px, 1fr\) auto minmax\(0, auto\); gap: 2px (\d+)px;/);
  assert.match(css, /\.quota-lines \{[^}]*overflow-wrap: anywhere;/);
  assert.match(css, /\.quota-lines b, \.quota-lines \.win \{ white-space: nowrap; \}/);  // 只有窗口名和剩余不换行
  assert.match(css, /\.quota-note \{[^}]*overflow-wrap: anywhere;/);
  assert.match(css, /\.agent \.body \{ flex: 1; min-width: 0; \}/);
  assert.match(css, /section\.right \{[^}]*padding: 16px;/);
  const scale = 18 / 14, wide = (s) => ui.run(`textWide(${JSON.stringify(s)})`) * scale;
  const room = 300 - 32 - 8 - 1 - 36 - 10;  // 内边距、滚动条、边线、头像、头像右边的空
  for (const value of ["100%", "<1%", "未知", "已重置", "查询失败"]) {
    const rest = room - wide("5 小时") - bar - wide(value) - 6 - gap * 3;
    assert.ok(rest >= 12 * scale, `${value} 剩 ${rest}px`);  // 最后一列至少放得下一个字，不会撑宽
  }
});
