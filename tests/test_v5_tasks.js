// node --test tests/test_v5_tasks.js
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { html, page } = require("./v5_dom");

function find(node, tag) {
  if (typeof node === "string") return [];
  return node.tagName === tag ? [node] : Array.from(node.children).flatMap((n) => find(n, tag));
}

function task(id, status, attrs) {
  return { id, key: "T-" + String(id).padStart(3, "0"), status, title: "任务" + id, ...attrs };
}

function board() {
  const ui = page("#tasks"), groups = ui.boxes["task-groups"];
  function render(tasks, auto = null) {
    const in_flight = tasks.find((t) => ["doing", "review", "reviewing", "approve"].includes(t.status));
    ui.renderState({ project_name: "cgm", tasks, in_flight }, auto);
  }
  const button = (label) => ui.buttons(groups).find((b) => ui.text(b) === label);
  return { ...ui, groups, render, button };
}

test("直接打开 #tasks、顶栏切换、历史导航保留群聊 iframe", () => {
  const { boxes: b, location, navigate } = page("#tasks");
  const frame = b.chat;
  assert.match(html, /<main [^>]*id="workbench"[^>]*>(?:(?!<\/main>)[\s\S])*<iframe id="chat"/);
  frame.src = "/chat?embed=1&group=cgm";
  function check(tasks) {
    assert.equal(location.hash, tasks ? "#tasks" : "");
    assert.equal(b.workbench.hidden, tasks);
    assert.equal(b["task-view"].hidden, !tasks);
    assert.equal(b["tab-tasks"]["aria-current"], tasks ? "page" : "false");
    assert.equal(b["tab-workbench"]["aria-current"], tasks ? "false" : "page");
    assert.equal(b.workbench.children[0], frame);
    assert.equal(frame.src, "/chat?embed=1&group=cgm");
  }
  check(true);
  b["tab-workbench"].click();
  check(false);
  b["tab-tasks"].click();
  check(true);
  navigate("#"); // 浏览器后退触发 hashchange
  check(false);
  assert.equal(page().boxes["task-view"].hidden, true);
});

const DEFAULT_SPEC = "## 需求\n\n## 验收标准\n- ";
const TEMPLATES = [
  ["新功能", "## 需求\n- \n\n## 验收标准\n- "],
  ["修复 Bug", "## 复现步骤\n1. \n\n## 预期与实际\n- 预期：\n- 实际：\n\n## 验收标准\n- 补充回归测试并通过"],
  ["调研", "## 调研目标\n- \n\n## 产出要求\n- 对比可行方案与推荐结论（不改业务代码）\n\n## 验收标准\n- "],
  ["评审意见返工", "## 返工背景\n- 对应任务 / 评审结论：\n\n## 修改清单\n1. \n\n## 验收标准\n- 逐条响应评审意见，相关测试通过"],
];

test("默认规格和每个模板的名称、全文", () => {
  const { boxes: b, buttons, text } = board();
  assert.equal(b["nt-spec"].value, DEFAULT_SPEC);
  assert.equal(b["nt-auto"].checked, false);
  const select = html.match(/<select id="nt-impl">([\s\S]*?)<\/select>/)[1];
  assert.match(select, /<option value="agy" disabled>Antigravity（待安全重测）<\/option>/);
  assert.deepEqual(Array.from(select.matchAll(/<option value="([^"]+)">(.*?)<\/option>/g), (m) => m.slice(1)),
    [["claude", "Claude"], ["codex", "Codex"]]);
  const templates = buttons(b.templates);
  assert.deepEqual(templates.map(text), TEMPLATES.map(([name]) => name));
  templates.forEach((btn, i) => {
    btn.click();
    assert.equal(b["nt-spec"].value, TEMPLATES[i][1]);
    assert.match(btn.className, /active/);
  });
});

test("新建时禁选同一人，切换实现者清除冲突，成功后保留评审者", async () => {
  const { boxes: b, reply, calls } = board();
  const impl = b["nt-impl"], review = b["nt-reviewer"];
  const options = html.match(/<select id="nt-reviewer">([\s\S]*?)<\/select>/)[1];
  review.append(...Array.from(options.matchAll(/<option value="(\w+)"/g), m => ({ value: m[1] })));
  assert.deepEqual(Array.from(review.children, o => o.value), ["auto", "claude", "codex", "agy"]);
  review.value = "codex";
  impl.value = "codex";
  impl.onchange();
  assert.equal(review.value, "auto");
  assert.deepEqual(Array.from(review.children, o => o.disabled), [false, false, true, true]);
  review.value = "claude";
  reply({ key: "T-002" });
  await b.newtask.onsubmit({ preventDefault() {} });
  assert.equal(calls[0][2].reviewer, "claude");
  assert.equal(review.value, "claude");
});

test("任务卡片可在开工前换实现者，评审前单独换评审者，调起后锁定对应选择", async () => {
  const { groups, render, reply, calls, text, button } = board();
  const a = { implementer: "codex", reviewer: "agy", can_implement: true, can_review: true, auto_start: true };
  function show(status, running) {
    render([task(1, status)], { owner: true, starts: { "T-001": "codex" }, tasks: {},
      assignments: { "T-001": a }, running: running && { task: "T-001", role: running } });
    return find(groups, "SELECT");
  }
  const [impl, review] = show("todo");
  assert.equal(impl.value, "codex");
  assert.equal(review.value, "agy");
  assert.ok(impl.children[2].disabled && review.children[2].disabled);
  impl.value = "claude";
  reply();
  await impl.onchange();
  assert.deepEqual(calls.pop(), ["POST", "/api/auto/tasks/T-001/start", { implementer: "claude", auto_start: true }]);
  assert.equal(show("todo", "first").length, 1);
  assert.equal(button("取消自动开工"), undefined);
  a.can_implement = false;
  const [during] = show("doing", "first");
  during.value = "auto";
  reply();
  await during.onchange();
  assert.deepEqual(calls.pop(), ["POST", "/api/auto/tasks/T-001/start", { reviewer: "auto" }]);
  assert.equal(show("review", "review").length, 0);
  a.can_review = false;
  assert.equal(show("reviewing").length, 0);
  assert.match(text(groups), /评审者 · Antigravity/);
});

test("新建按表单逐字段发送，失败保留输入，成功恢复默认规格并保留自动开工", async () => {
  const { boxes: b, calls, reply, refreshes } = board();
  const submit = () => b.newtask.onsubmit({ preventDefault() {} });
  for (const auto of [false, true]) {
    const expected = { title: " 标题 <img> ", spec: "规格\n<script>1</script>", implementer: auto ? "codex" : "claude",
      reviewer: auto ? "claude" : "codex", auto_start: auto };
    b["nt-title"].value = expected.title;
    b["nt-spec"].value = expected.spec;
    b["nt-impl"].value = expected.implementer;
    b["nt-reviewer"].value = expected.reviewer;
    b["nt-auto"].checked = auto;
    reply({ detail: [{ msg: "输入错误" }] }, 422);
    await submit();
    assert.deepEqual(calls.at(-1), ["POST", "/api/auto/tasks", expected]);
    assert.deepEqual({ title: b["nt-title"].value, spec: b["nt-spec"].value, implementer: b["nt-impl"].value,
      reviewer: b["nt-reviewer"].value, auto_start: b["nt-auto"].checked }, expected);
    assert.match(b["nt-error"].textContent, /创建失败：输入错误/);
    reply({ key: "T-010", ...expected });
    await submit();
    assert.deepEqual(calls.at(-1), ["POST", "/api/auto/tasks", expected]);
    assert.equal(b["nt-error"].textContent, "");
    assert.equal(b["nt-title"].value, "");
    assert.equal(b["nt-spec"].value, DEFAULT_SPEC);
    assert.equal(b["nt-auto"].checked, auto);
    assert.equal(b.toast.textContent, "已创建 T-010" + (auto ? "，等待 Codex 自动开工" : ""));
  }
  assert.equal(refreshes(), 2);
});

test("没勾自动开工的任务创建后写明怎么开工，开工以后不再显示（T-154）", async () => {
  const { boxes: b, reply, render, text } = board();
  const auto = { owner: true, enabled: true, tasks: {}, starts: { "T-010": null }, assignments: { "T-010": { implementer: "claude", reviewer: "codex", can_implement: true } } };
  const create = async (auto_start) => {
    b["nt-title"].value = "标题";
    reply({ key: "T-010", implementer: "claude", reviewer: "codex", auto_start });
    await b.newtask.onsubmit({ preventDefault() {} });
  };
  const note = (status, more = {}) => { render([task(10, status)], { ...auto, ...more }); return text(b["nt-created"]); };
  await create(false);
  assert.match(note("todo"), /^T-010 已创建，还没有开工。要开工，在这个任务上点「由 Claude 自动开工」；也可以自己来：点「复制指令」/);
  assert.match(note("todo", { enabled: false }), /再打开页面顶部的「自动流转」开关/);
  assert.equal(note("todo", { starts: { "T-010": "claude" } }), "");
  assert.equal(note("doing"), "");
  await create(true);
  assert.equal(note("todo"), "");
});

test("在途、待领取、已阻塞和已完成的分组计数，已完成默认折叠且刷新保留展开状态", () => {
  const { groups, render, button, text } = board();
  const tasks = ["todo", "done", "reviewing", "todo", "blocked", "done"].map((s, i) => task(i, s));
  render(tasks);
  const sections = () => find(groups, "SECTION");
  assert.deepEqual(sections().map((s) => text(s.children[0])), ["在途 1", "待领取 2", "已阻塞 1", "已完成 2"]);
  const keys = () => sections().map((s) => find(s, "ARTICLE").map((a) => text(a).slice(0, 5)));
  assert.deepEqual(keys(), [["T-002"], ["T-000", "T-003"], ["T-004"], ["T-001", "T-005"]]);
  const done = () => sections()[3].children[1];
  assert.ok(done().hidden);
  button("已完成 2").click();
  render(tasks);
  assert.ok(!done().hidden);
  assert.deepEqual(keys()[3], ["T-001", "T-005"]);
  button("已完成 2").click();
  assert.ok(done().hidden);
  render([]);
  assert.equal(text(sections()[0].children[0]), "在途 0");
});

test("依赖阻塞显示实际任务号，不能手动解除", () => {
  const { groups, render, text } = board();
  render([task(5, "blocked", { waiting_for: ["T-003", "T-004"] })]);
  assert.match(text(groups), /等待 T-003、T-004 完成后自动解锁/);
  assert.doesNotMatch(text(groups), /解除阻塞/);
});

test("七种状态的卡片各有哪些标签和按钮，显示持有者、实现者和时间", () => {
  const { groups, render, button, buttons, text } = board();
  for (const [status, wantTags, wantButtons] of [
    ["doing", ["stale", "篡改"], ["释放", "阻塞"]],
    ["review", ["篡改", "有未提交改动"], ["阻塞"]],
    ["reviewing", ["篡改"], ["释放", "阻塞"]],
    ["approve", ["篡改"], ["提交并完成", "完成", "打回", "阻塞"]],
    ["todo", [], ["阻塞"]],
    ["blocked", ["篡改"], ["解除阻塞"]],
    ["done", ["篡改（已恢复）"], []],
  ]) {
    const t = task(1, status, { owner: "claude", implementers: "codex", updated_at: "2025-01-01T09:12:00",
      stale: status === "doing", tamper: status !== "todo", tamper_recovered: status === "done", has_wip: status === "review" });
    render([t]);
    if (status === "done") button("已完成 1").click();
    const [card] = find(groups, "ARTICLE");
    assert.match(text(card), /持有：Claude · 实现：Codex · 01-01 09:12/);
    const tags = find(card, "SPAN").filter((n) => /\b(stale|tamper|recovered|wip)\b/.test(n.className));
    assert.deepEqual(tags.map(text), wantTags, status);
    assert.deepEqual(buttons(card).filter((b) => b.className !== "task-title").map(text), ["复制指令", ...wantButtons], status);
  }
});

test("持有者写明是自动调起的还是人工会话，以及领取时间（T-137）", () => {
  const { groups, render, text } = board();
  const meta = (attrs, auto) => {
    render([task(1, "doing", { implementers: "claude", updated_at: "2025-01-01T09:30:00", ...attrs })], auto);
    return text(find(groups, "ARTICLE")[0]).match(/持有：.*? · 实现：/)[0];
  };
  const held = { owner: "claude", claimed_at: "2025-01-01T09:12:00" }, auto = { tasks: {} };
  assert.equal(meta(held, { ...auto, auto_held: "T-001" }), "持有：Claude（自动调起） · 领取于 01-01 09:12 · 实现：");
  for (const other of [null, "T-002"])  // 没有自动调起的，或者是别的任务
    assert.equal(meta(held, { ...auto, auto_held: other }), "持有：Claude（人工会话） · 领取于 01-01 09:12 · 实现：");
  assert.equal(meta(held, auto), "持有：Claude · 领取于 01-01 09:12 · 实现：");  // 读不到是哪一种：不猜
  assert.equal(meta({ owner: null, claimed_at: "2025-01-01T09:12:00" }, { ...auto, auto_held: null }), "持有：无 · 实现：");
});

test("标题打开交接包，标题、规格、笔记和正文均为纯文本", async () => {
  const { render, boxes: b, button, reply, calls } = board();
  const htmlText = "<img src=x onerror=alert(1)><script>1</script>";
  const t = task(5, "todo", { title: htmlText, spec: htmlText });
  render([t]);
  const title = button(htmlText);
  assert.equal(title.children[0], htmlText);
  reply({ task: t, notes: [{ body: htmlText }], packet: htmlText });
  await title.click();
  assert.deepEqual(calls, [["GET", "/api/tasks/5", undefined]]);
  assert.ok(b.detail.open);
  assert.equal(b["d-title"].textContent, "T-005 " + htmlText);
  assert.equal(b["d-spec"].textContent, htmlText);
  assert.ok(b["d-notes"].textContent.endsWith(htmlText));
  assert.equal(b["d-packet"].textContent, htmlText);
});

const auto = { owner: true, max_rounds: 3, tasks: {
  "T-001": { rounds: 2, paused: "达到上限", logs: ["1-claude.log", "2-codex.log"], done: false },
  "T-002": { rounds: 1, paused: "旧原因", logs: ["1-codex.log"], done: true },
  "T-003": { rounds: 2, logs: [], done: true },
} };
const tasks = [task(1, "todo"), task(2, "done"), task(3, "done"), task(4, "done")];

test("启动失败原因在评审和返工卡片可见，中断任务保留两种释放操作", async () => {
  const { boxes, groups, render, text, button, buttons, reply, calls, click } = board();
  for (const status of ["review", "todo"]) {
    render([task(1, status)], { tasks: {}, enabled: false, halt: "检测到受保护路径 AGENTS.md" });
    assert.match(text(groups), /检测到受保护路径 AGENTS.md/);
  }
  const interruption = { agent: "codex", role: "review", round: 2, since: "2026-12-19T14:26:00+00:00" };
  render([task(1, "reviewing")], { enabled: false, tasks: {}, interrupted: "T-001", interruption });
  for (const box of [groups, boxes.task]) assert.match(text(box), /已中断 · Codex · 开始于 .*\d\d:\d\d/);
  for (const label of ["释放", "释放并继续"]) {
    assert.ok(button(label));
    assert.ok(buttons().some((b) => text(b) === label));
  }
  assert.deepEqual(calls, []);
  reply({ error: "自动流转配置有误" }, 400);
  await click("释放并继续");
  assert.match(text(boxes["task-error"]), /自动流转配置有误/);
  reply();
  await button("释放并继续").click();
  assert.deepEqual(calls, Array(2).fill(["POST", "/api/auto/tasks/T-001/recover", {}]));
  render([task(1, "doing")], { enabled: true, tasks: {}, running: { task: "T-001" } });
  assert.equal(button("释放并继续"), undefined);
  assert.ok(button("释放"));
});

test("自动开工卡片显示开关、配置、标记、在途、人工确认、暂停、限流和工作区状态", () => {
  const { groups, render, text } = board();
  const state = { owner: true, enabled: true, starts: { "T-001": "codex" }, tasks: {} };
  const show = (overrides, extra = [], attrs = {}) => {
    render([task(1, "todo", attrs), ...extra], { ...state, ...overrides });
    return text(find(groups, "ARTICLE").find((card) => text(card).startsWith("T-001")));
  };
  assert.match(show({ enabled: false }), /自动流转开关已关闭/);
  assert.match(show({ enabled: false, start_error: "读不了 .nexus\/auto.toml" }), /读不了 .nexus\/auto.toml/);
  assert.match(show({ starts: { "T-001": null } }), /未勾选自动开工/);
  for (const status of ["doing", "review", "reviewing"]) {
    assert.match(show({}, [task(2, status)]), /有在途任务 T-002/);
  }
  assert.match(show({}, [task(2, "approve")]), /T-002 等待人工确认/);
  assert.match(show({ tasks: auto.tasks }), /已暂停：达到上限/);
  assert.match(show({ dirty: true }), /工作区有未提交改动/);
  assert.doesNotMatch(show({ dirty: true }, [], { has_wip: true }), /工作区有未提交改动/);
  assert.match(show({ runs: 5, daily_runs: 5 }), /到了本项目每日上限（5 \/ 5 次），明天自动继续/);
  assert.match(show({ global: { runs: 50, limit: 50, agents: {} } }), /到了所有项目合计的每日上限（50 \/ 50 次），明天自动继续/);
  assert.match(show({}), /自动开工 · Codex · 等待调度/);
});

// T-144：额度用完、恢复时间到了却没有继续时，任务卡、右栏和自动流转的状态里都写明现在在等什么
const FAR = "2099-01-01T12:00:00", MEMBER = { api: false, problem: "" };  // 没有时区的按本机时间：断言不随时区变
const API = { api: true, problem: "", connection: 3, name: "x", limit: 5, today: 5, unknown: 0, freed: 0, running: 0, left: 0, full: true, until: null };
const KINDS = [["待评审", task(1, "review"), "等待自动评审"], ["返工", task(1, "todo"), "等待自动返工"], ["第一次实现", task(1, "todo"), "自动开工 · Codex"]];
const REASONS = [
  ["额度用完的恢复时间", { limited: { codex: { until: FAR, auto: true, origin: "（来自 账号额度）" } } }, "Codex 额度用完，预计 01-01 12:00 恢复"],
  ["人设的限流", { limited: { codex: { until: FAR, auto: false, origin: "（来自 beta）" } } }, "Codex 有人设的限流，到 01-01 12:00（来自 beta）"],
  ["本项目每日上限", { runs: 12 }, "到了本项目每日上限（12 / 12 次），明天自动继续"],
  ["全局每日上限", { global: { runs: 50, limit: 50, problem: "", agents: {} } }, "到了所有项目合计的每日上限（50 / 50 次），明天自动继续"],
  ["全局上限读不了", { global: { runs: 1, limit: null, problem: "limits.toml 格式不对", agents: {} } }, "limits.toml 格式不对"],
  ["开关关着", { enabled: false }, "自动流转开关已关闭"],
  ["别的项目占用名额", { global: { runs: 1, limit: 50, problem: "", agents: { codex: [{ project: "beta", key: "beta-1", task: "T-003" }] }, parallel: { on: false } } }, "Codex 的名额被别的项目占用（正在 beta T-003）"],
  ["今天的 API 费用", { api: { claude: MEMBER, codex: API } }, "Codex：今天的费用到了每日上限，不再启动，明天自动继续"],
  ["没有挡住的", {}, "等待调度"],
];
function held(t, overrides = {}, extra = [], view = "#tasks") {
  const ui = page(view), first = t === KINDS[2][1];
  const a = { enabled: true, owner: true, halt: "", max_rounds: 3, runs: 1, daily_runs: 12, tasks: {}, starts: first ? { "T-001": "codex" } : {}, dir: "D:\\data\\auto-runs\\cgm-1",
    candidates: { "T-001": ["codex"] }, limited: {}, waiting: {}, api: { claude: MEMBER, codex: MEMBER }, global: { runs: 1, limit: 50, problem: "", agents: {} }, ...overrides };
  const tasks = [t, ...extra];
  ui.renderState({ project_name: "cgm", tasks, agents: [], in_flight: tasks.find((x) => ["doing", "review", "reviewing", "approve"].includes(x.status)) || null }, a);
  const card = (key = "T-001") => ui.text(find(ui.boxes["task-groups"], "ARTICLE").find((c) => ui.text(c).startsWith(key)));
  return { ...ui, card, panel: ui.text(ui.boxes["auto-panel"]), settings: () => { const at = held(t, overrides, extra, "#settings"); return at.text(at.boxes["settings-sections"]); }, side: ui.text(ui.boxes.task) };
}
for (const [name, overrides, said] of REASONS) test(`在等什么：${name}，任务卡和自动流转状态都写明（T-144）`, () => {
  for (const [kind, t, label] of KINDS) {
    const ui = held(t, overrides);
    assert.ok(ui.card().includes(`${label} · ${said}`), `${kind}：${ui.card()}`);
    assert.ok(ui.panel.includes(`T-001：${said}`), `${kind}：${ui.panel}`);
    assert.ok(ui.settings().includes(`现在在等什么T-001${said}`), `${kind}：设置页`);
    if (t.status === "review") assert.ok(ui.side.includes(said), ui.side);
    if (said !== "等待调度") assert.ok(!ui.card().includes("等待调度"));
  }
});

test("在等什么：几家里还有能调起的就不写别家的原因；都不行时每家各写一条（T-144）", () => {
  const review = KINDS[0][1], candidates = { "T-001": ["codex", "claude"] }, codex = REASONS[0][1].limited.codex;
  assert.match(held(review, { candidates, limited: { codex } }).card(), /等待自动评审 · 等待调度/);
  assert.match(held(review, { candidates, limited: { codex, claude: { until: FAR, auto: false, origin: "" } } }).card(),
    /Codex 额度用完，预计 01-01 12:00 恢复 · Claude 有人设的限流，到 01-01 12:00/);
});

test("在等什么：允许并行时，别的项目只占一个名额不算挡住；占满或者就是本项目占着才算（T-144）", () => {
  const at = (...held) => ({ global: { runs: 1, limit: 50, problem: "", agents: { codex: held }, parallel: { on: true } } });
  const beta = { project: "beta", key: "beta-1", task: "T-003" }, mine = { project: "cgm", key: "cgm-1", task: "T-009" };
  const show = (...list) => held(KINDS[0][1], at(...list)).card();
  assert.match(show(beta), /等待调度/);
  assert.match(show(beta, mine), /名额被别的项目占用（正在 beta T-003、cgm T-009）/);
  assert.match(show(mine), /名额被占用（正在 cgm T-009）/);
});

test("在等什么：前面有别的任务时写排在谁后面；正在运行的不列；原因相同的合成一行（T-144）", () => {
  const candidates = { "T-001": ["codex"], "T-002": ["codex"] }, limited = REASONS[0][1].limited, two = [task(2, "todo")];
  const first_wait = { codex: { used: 50.01, limit: 50, reset: FAR } };
  const waiting = held(KINDS[2][1], { candidates, first_wait }, two);
  assert.match(waiting.card(), /已用 50.01%/);
  assert.match(waiting.card("T-002"), /等待自动返工 · 等待调度/);  // 同一家返工不受首次开工上限影响
  assert.doesNotMatch(waiting.card("T-002"), /排在|五小时额度/);
  let ui = held(KINDS[1][1], { candidates, limited }, two);
  assert.match(ui.card("T-002"), /等待自动返工 · Codex 额度用完，预计 01-01 12:00 恢复 · 排在 T-001 后面/);
  assert.doesNotMatch(ui.card(), /排在/);
  ui = held(KINDS[1][1], { candidates, tasks: { "T-001": { rounds: 1, paused: "等你处理" } } }, two);
  assert.match(ui.card("T-002"), /等待自动返工 · 等待调度/);  // 暂停的不挡后面的
  assert.match(ui.panel, /T-001：已暂停，要点「继续」T-002：等待调度/);
  assert.match(held(KINDS[1][1], { candidates, enabled: false }, two).panel, /T-001、T-002：自动流转开关已关闭/);
  ui = held(KINDS[0][1], { running: { task: "T-001", role: "review", agent: "codex", since: "2026-12-29T08:00:00Z" } });
  assert.doesNotMatch(ui.card() + ui.panel + ui.settings(), /等待自动评审|T-001：|在等什么/);
  assert.match(held(KINDS[0][1], { enabled: false, halt: "人点了停止" }).panel, /T-001：自动流转已停下/);
});

test("暂停原因里的恢复时间换成本机时间，并写明到了时间也不会自动继续（T-144）", () => {
  const paused = (why) => held(KINDS[0][1], { tasks: { "T-001": { rounds: 1, paused: why } } }).card();
  const text = paused(`没有可用的评审方（codex 被标记限流至 ${FAR}（来自 cgm）），等你处理`);
  assert.match(text, /被标记限流至 01-01 12:00（来自 cgm）），等你处理。到了时间也不会自动继续，要点「继续」/);
  assert.doesNotMatch(text, /2099|等待自动评审/);
  assert.doesNotMatch(paused("已达自动轮数上限"), /到了时间/);
});

test("写着的恢复时间过了，页面自己重新读一次；没有过期的限流时不请求接口（T-144）", () => {
  const reads = (until, reset) => {
    const ui = held(KINDS[0][1], { limited: { codex: { until, auto: true, origin: "" } }, first_wait: reset ? { codex: { reset } } : {} });
    return ui.run(`(() => { let n = 0; const old = refresh; refresh = () => { n++; }; rereadExpired(); refresh = old; return n; })()`);
  };
  assert.deepEqual([reads(FAR), reads("2020-01-01T00:00:00Z")], [0, 1]);
  assert.deepEqual([reads(FAR, FAR), reads(FAR, "2020-01-01T00:00:00Z")], [0, 1]);
});

test("工作区改动属于别的任务时写明等哪个任务，不属于任何任务时才提示先提交或清理", () => {
  const { groups, render, text } = board();
  const state = { owner: true, enabled: true, starts: { "T-001": "codex" }, tasks: {}, dirty: true };
  const show = (extra, overrides = {}, key = "T-001") => {
    render([task(1, "todo"), ...extra], { ...state, ...overrides });
    return text(find(groups, "ARTICLE").find((card) => text(card).startsWith(key)));
  };
  const clean = /工作区有未提交改动，请先提交或清理/, wip = { has_wip: true };

  // 改动属于等返工的 T-012：只说在等它，不叫人去提交或清理
  const waiting = show([task(12, "todo", wip)]);
  assert.match(waiting, /自动开工 · Codex · 等 T-012 完成后开工/);
  assert.doesNotMatch(waiting, clean);
  assert.doesNotMatch(show([task(12, "todo", wip)], {}, "T-012"), /完成后开工|请先提交或清理/);  // T-012 自己不等

  // 几个任务都有遗留改动：写调度器会先做的那个（没有暂停、编号最小）；都暂停或阻塞了也写明改动属于谁
  assert.match(show([task(13, "todo", wip), task(12, "todo", wip)]), /等 T-012 完成后开工/);
  const paused = { tasks: { "T-012": { rounds: 3, paused: "达到上限" } } };
  assert.match(show([task(12, "todo", wip), task(13, "todo", wip)], paused), /等 T-013 完成后开工/);
  assert.match(show([task(12, "todo", wip)], paused), /等 T-012 完成后开工/);
  assert.match(show([task(12, "blocked", wip)]), /等 T-012 完成后开工/);

  // 改动不属于任何任务（人改的）：自动开工和返工的卡片都提示先提交或清理
  for (const extra of [[], [task(12, "todo")], [task(12, "done", wip)]]) {
    assert.match(show(extra), clean);
    assert.doesNotMatch(show(extra), /完成后开工/);
  }
  assert.match(show([task(12, "todo")], {}, "T-012"), clean);
  assert.doesNotMatch(show([task(12, "todo")], { enabled: false }, "T-012"), clean);
  assert.doesNotMatch(show([task(12, "todo", wip)], { dirty: false }), /完成后开工|请先提交或清理/);
});

test("有任务目录的任务显示目录和主目录的变化，只看自己的目录能不能开工（T-105）", () => {
  const { groups, render, text } = board();
  const dir = { path: "F:/x-wt/T-001", branch: "task/T-001", wait: "", main: [] };
  const show = (extra = [], overrides = {}, own = {}, key = "T-001") => {
    render([task(1, "todo"), ...extra], { owner: true, enabled: true, starts: { "T-001": "codex" }, tasks: {}, dirs: { "T-001": { ...dir, ...own } }, ...overrides });
    return text(find(groups, "ARTICLE").find((card) => text(card).startsWith(key)));
  };
  assert.match(show([], { dirty: true }), /等待调度/);  // 主目录有改动不挡它
  assert.match(show(), /任务目录：F:\/x-wt\/T-001（分支 task\/T-001）/);
  assert.doesNotMatch(show(), /主目录也有变化/);
  assert.match(show([], {}, { wait: "任务目录里有改动" }), /任务目录里有改动/);
  // 它的遗留改动在自己的目录里：主目录的改动不能算到它头上
  render([task(1, "todo", { has_wip: true }), task(2, "todo")], { owner: true, enabled: true, starts: { "T-002": "codex" }, tasks: {}, dirty: true, dirs: { "T-001": dir } });
  assert.match(text(find(groups, "ARTICLE").find((card) => text(card).startsWith("T-002"))), /工作区有未提交改动，请先提交或清理/);

  const main = [{ agent: "claude", role: "first", round: 1, at: "2026-12-26T08:00:00+00:00", changes: ["app.py（已提交）", "<b>x</b>.txt"] },
    { agent: "nexus", role: "test", round: 1, at: "2026-12-26T09:00:00+00:00", changes: ["mine.txt"] }];
  const seen = show([], {}, { main });
  assert.match(seen, /运行期间主目录也有变化（2 次），请核对是不是你自己改的/);
  assert.match(seen, /RelayTern 全量测试期间：mine\.txt/);
  assert.match(seen, /Claude 第一次实现期间：app\.py（已提交）、<b>x<\/b>\.txt/);  // 路径按纯文本显示
});

test("待领取任务卡片可选实现方补设或取消，已调起、返工和无锁看板不能修改", async () => {
  const { render, button, calls, reply, refreshes } = board();
  const show = (starts, overrides) => render(tasks, { owner: true, tasks: {}, starts, ...overrides });
  const checked = { "T-001": "codex" }, unchecked = { "T-001": null };
  show(unchecked);
  assert.ok(button("由 Claude 自动开工"));
  reply();
  await button("由 Codex 自动开工").click();
  show(checked);
  reply();
  await button("取消自动开工").click();
  assert.deepEqual(calls, [true, false].map(auto_start =>
    ["POST", "/api/auto/tasks/T-001/start", { auto_start, implementer: "codex" }]));
  assert.equal(refreshes(), 2);
  show(checked, { running: { task: "T-001", agent: "codex", role: "first" } });
  assert.equal(button("取消自动开工"), undefined);
  show({});
  assert.equal(button("由 Codex 自动开工"), undefined);
  show(unchecked, { owner: false });
  assert.equal(button("由 Claude 自动开工"), undefined);
});

test("自动轮数、暂停原因、继续请求和日志链接，已完成不再显示继续", async () => {
  const { groups, render, button, text, reply, calls } = board();
  render(tasks, auto);
  button("已完成 3").click();
  assert.match(text(groups), /自动 2 \/ 3 轮.*已暂停：达到上限/);
  assert.match(text(groups), /已完成 · 自动 1 轮/);
  assert.doesNotMatch(text(groups), /旧原因/);
  assert.equal(text(groups).match(/继续/g).length, 1);
  const links = find(groups, "A");
  assert.deepEqual(links.map((a) => a.href), ["/api/auto/logs/T-001/1-claude.log", "/api/auto/logs/T-001/2-codex.log",
    "/api/auto/logs/T-002/1-codex.log"]);
  assert.ok(links.every((a) => a.target === "_blank" && a.rel === "noopener noreferrer" && a.href.endsWith(text(a))));
  reply();
  await button("继续").click();
  assert.deepEqual(calls, [["POST", "/api/auto/tasks/T-001/resume", {}]]);
});

test("清理仅限本实例负责的已完成自动记录，取消不请求，刷新不扩大清单，失败可重试", async () => {
  const { boxes: b, render, button, reply, calls } = board();
  render(tasks, { ...auto, owner: false });
  assert.equal(button("清理日志"), undefined);
  render(tasks, auto);
  button("清理日志").click();
  assert.equal(b["clean-list"].textContent, "T-002（1 个日志文件）T-003（没有日志文件，只清除轮数记录）");
  b["clean-cancel"].click();
  assert.ok(!b["clean-dialog"].open);
  button("清理日志").click();
  b["clean-dialog"].escape();
  assert.equal(calls.length, 0);
  button("清理日志").click();
  render(tasks, { ...auto, tasks: { ...auto.tasks, "T-004": { done: true, logs: [] } } });
  reply({ error: "无法删除" }, 400);
  await b["clean-ok"].click();
  assert.match(b["clean-error"].textContent, /清理失败：无法删除/);
  assert.ok(b["clean-dialog"].open);
  reply();
  const pending = b["clean-ok"].click();
  b["clean-dialog"].escape();
  b["clean-ok"].click();
  assert.ok(b["clean-dialog"].open);
  await pending;
  assert.deepEqual(calls, Array(2).fill(["POST", "/api/auto/clean", { tasks: ["T-002", "T-003"] }]));
  assert.ok(!b["clean-dialog"].open);
  assert.match(b.toast.textContent, /已清理 2 个/);
});
