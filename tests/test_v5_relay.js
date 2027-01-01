// node --test tests/test_v5_relay.js
// T-077：接力线。各种经过怎么分步、三处画法、图例、新建预览、任务详情的竖向时间线；功能对照表 T、K、D 开头的功能都还在。
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { html, page, styles, palettes, luminance } = require("./v5_dom");

const T0 = Date.parse("2026-01-01T09:00:00Z"), MIN = 60000;
const at = (min) => new Date(T0 + min * MIN).toISOString();
// 事件写成 [谁, 动作, 前状态, 后状态]，每个隔 10 分钟
const log = (...rows) => rows.map(([actor, action, from_status, to_status], i) => ({ id: i + 1, actor, action, from_status, to_status, created_at: at(i * 10) }));
const CREATE = ["human", "create", null, "todo"];
const claim = (who) => [who, "claim", "todo", "doing"], submit = (who) => [who, "submit", "doing", "review"];
const take = (who) => [who, "claim", "review", "reviewing"], pass = (who) => [who, "review_pass", "reviewing", "approve"];
const fail = (who) => [who, "review_fail", "reviewing", "todo"], DONE = ["human", "done", "approve", "done"];
const FIRST = [CREATE, claim("claude"), submit("claude"), take("codex")];  // 走到第 1 轮评审

const ui = page();
function steps(events, task, auto = null, target = ui) {  // 每步写成「文字|哪条线|状态[|bad][|test]」
  return JSON.parse(target.run(`A = ${JSON.stringify(auto)}; JSON.stringify(trailSteps(${JSON.stringify(events)}, ${JSON.stringify({ key: "T-007", ...task })})
    .map((x) => [stepName(x), x.a, x.k, x.bad && "bad", x.test && "test"].filter(Boolean).join("|")))`));
}
function walk(node, match) {
  if (!node || typeof node === "string") return [];
  return (match(node) ? [node] : []).concat(Array.from(node.children).flatMap((n) => walk(n, match)));
}
const cls = (n) => String(n.className || n.class || "").split(" ");
const has = (node, name) => walk(node, (n) => cls(n).includes(name));
const texts = (nodes) => nodes.map((n) => ui.text(n));

// ---------- 各种经过 ----------

test("一次通过", () => {
  assert.deepEqual(steps(log(...FIRST, pass("codex"), DONE), { status: "done", implementers: "claude" }),
    ["你创建|human|past", "Claude 首次实现|claude|past", "Codex 第 1 轮通过|codex|past", "你提交并完成|human|past"]);
});

test("打回后返工：打回是坏点，返工单独一步，轮次递增", () => {
  const events = log(...FIRST, fail("codex"), claim("claude"), submit("claude"), take("codex"), pass("codex"));
  assert.deepEqual(steps(events, { status: "approve", implementers: "claude" }),
    ["你创建|human|past", "Claude 首次实现|claude|past", "Codex 第 1 轮打回|codex|past|bad", "Claude 返工|claude|past", "Codex 第 2 轮通过|codex|past", "等你确认|human|now"]);
  // 刚打回：下一步仍是同一个实现者返工，再评审、确认
  assert.deepEqual(steps(events.slice(0, 5), { status: "todo", implementers: "claude" }).slice(2),
    ["Codex 第 1 轮打回|codex|past|bad", "Claude 返工|claude|next", "Codex 评审（自动挑选）|codex|next", "你确认并提交|human|next"]);
  // 人工打回也是坏点
  assert.equal(steps(log(...FIRST, pass("codex"), ["human", "reject", "approve", "todo"]), { status: "todo" })[3], "你打回|human|past|bad");
});

test("换评审者：第 2 轮换成另一家，线走到另一条", () => {
  const events = log(...FIRST, fail("codex"), claim("claude"), submit("claude"), take("agy"));
  assert.deepEqual(steps(events, { status: "reviewing", owner: "agy", implementers: "claude" }).slice(2),
    ["Codex 第 1 轮打回|codex|past|bad", "Claude 返工|claude|past", "Antigravity 第 2 轮评审中|agy|now", "你确认并提交|human|next"]);
  // 还没领取时按指定的评审者写
  assert.deepEqual(steps(events.slice(0, 7), { status: "review", implementers: "claude" }, { assignments: { "T-007": { reviewer: "agy" } } }).slice(-2),
    ["等 Antigravity 评审|agy|now", "你确认并提交|human|next"]);
});

test("交还：做到一半自己交还，换人接着做", () => {
  const events = log(CREATE, claim("claude"), ["claude", "handoff", "doing", "todo"], claim("codex"));
  assert.deepEqual(steps(events, { status: "doing", owner: "codex", implementers: "claude,codex" }),
    ["你创建|human|past", "Claude 首次实现中交还|claude|past|bad", "Codex 继续实现中|codex|now", "Antigravity 评审（自动挑选）|agy|next", "你确认并提交|human|next"]);
  assert.equal(steps(log(...FIRST, ["codex", "handoff", "reviewing", "review"]), { status: "review" })[2], "Codex 第 1 轮评审中交还|codex|past|bad");
});

test("释放：人工释放算中断，不算自己交还", () => {
  const events = log(CREATE, claim("claude"), ["human", "handoff", "doing", "todo"], claim("claude"));
  assert.deepEqual(steps(events, { status: "doing", owner: "claude" }).slice(1, 3), ["Claude 首次实现中断，已释放|claude|past|bad", "Claude 继续实现中|claude|now"]);
  // 调用中断、等人释放：当前这一步就是红圈
  assert.equal(steps(log(CREATE, claim("claude")), { status: "doing", owner: "claude" }, { interrupted: "T-007" })[1], "Claude 首次实现中断|claude|now|bad");
});

test("阻塞后解除：做到一半的那步算中断，阻塞和解除各一步", () => {
  const events = log(CREATE, claim("claude"), ["human", "block", "doing", "blocked"], ["human", "unblock", "blocked", "todo"], claim("claude"));
  assert.deepEqual(steps(events, { status: "doing", owner: "claude" }).slice(0, 5),
    ["你创建|human|past", "Claude 首次实现因阻塞中断|claude|past|bad", "你阻塞|human|past", "你解除阻塞|human|past", "Claude 继续实现中|claude|now"]);
  // 前置任务完成后的自动解锁不是谁做的一步
  assert.deepEqual(steps(log(["human", "create", null, "blocked"], ["human", "unlock", "blocked", "todo"]), { status: "todo" }), ["你创建|human|past"]);
});

test("测试失败退回：画在评审者那条线上的坏方块，然后返工", () => {
  const events = log(...FIRST, pass("codex"), ["nexus", "test_fail", "approve", "todo"], claim("claude"));
  assert.deepEqual(steps(events, { status: "doing", owner: "claude", implementers: "claude" }).slice(2, 5),
    ["Codex 第 1 轮通过|codex|past", "RelayTern 运行全量测试，失败，退回返工|codex|past|bad|test", "Claude 返工中|claude|now"]);
});

test("只有创建事件：没有指定实现者时只有一步，指定了就把后面画成虚线", () => {
  assert.deepEqual(steps(log(CREATE), { status: "todo" }), ["你创建|human|past"]);
  assert.deepEqual(steps(log(CREATE), { status: "todo" }, { assignments: { "T-007": { implementer: "claude", reviewer: "codex" } } }),
    ["你创建|human|past", "Claude 实现|claude|next", "Codex 评审|codex|next", "你确认并提交|human|next"]);
  assert.deepEqual(steps([], {}), []);
});

test("不认识的动作、成员和状态不报错，也不多出步骤", () => {
  const plain = log(...FIRST), odd = log(CREATE, ["someone", "mystery", null, null], claim("claude"), ["claude", "reclaim", "doing", "doing"],
    submit("claude"), take("codex"), ["codex", "tamper", "reviewing", "reviewing"], ["robot", "new_action", undefined, undefined]);
  const t = { status: "reviewing", owner: "codex", implementers: "claude" };
  assert.deepEqual(steps(odd, t), steps(plain, t));
  const strange = JSON.stringify(log(["someone", "future", null, "paused"], ["robot", "x", "paused", "elsewhere"], ["robot", "y", "todo", "doing"]));
  const box = ui.run(`(() => { const steps = trailSteps(${strange}, { key: "T-007", status: "doing" });
    return el("div", null, relayLine(steps, "compact"), relayLine(steps, "tiny"), relayDown(steps, eventSays(${strange}, []), [])); })()`);
  assert.match(ui.text(box), /robot 首次实现中/);
});

test("事件还没读到时先按任务状态画出现在在谁那里", () => {
  assert.deepEqual(steps(undefined, { status: "doing", owner: "codex", implementers: "codex" }), ["Codex 首次实现中|codex|now", "Claude 评审（自动挑选）|claude|next", "你确认并提交|human|next"]);
  assert.equal(steps(log(...FIRST), { status: "approve", implementers: "claude" }).at(-1), "等你确认|human|now");
});

// ---------- 全量测试 ----------

test("全量测试有记录才画：运行中、通过、作废、已完成任务留下的日志；没有记录时不画", () => {
  const events = log(...FIRST, pass("codex")), approve = { status: "approve", implementers: "claude" };
  const middle = (auto) => steps(events, approve, auto).slice(3);
  const result = { at: at(45), seconds: 120, passed: 3 };
  assert.deepEqual(middle({ tests: { "T-007": null } }), ["等你确认|human|now"]);
  assert.deepEqual(middle({ tests: { "T-007": result } }), ["RelayTern 运行全量测试，通过|codex|past|test", "等你确认|human|now"]);
  const command = ["python", "-m", "pytest", "-m", "not slow"];  // 带筛选的不写成全量测试（T-120）
  assert.deepEqual(middle({ tests: { "T-007": { ...result, command } } }), ["RelayTern 运行测试，通过（筛选：not slow）|codex|past|test", "等你确认|human|now"]);
  const wide = ui.run(`A = ${JSON.stringify({ tests: { "T-007": { ...result, command } } })};
    relayLine(trailSteps(${JSON.stringify(events)}, { key: "T-007", status: "approve" }), "full", "", 3000)`);
  assert.ok(has(wide, "step-name").map(ui.text).some((s) => s.startsWith("测试通过（筛选：not slow）")));
  assert.deepEqual(middle({ tests: { "T-007": { ...result, stale: true } } }), ["RelayTern 运行全量测试，结果已作废|codex|past|test", "等你确认|human|now"]);
  assert.deepEqual(middle({ running: { task: "T-007", role: "test", agent: "nexus", since: at(41) } }), ["RelayTern 运行全量测试|codex|now|test", "你确认并提交|human|next"]);
  const done = (logs) => steps(events.concat(log(DONE)), { status: "done" }, { tasks: { "T-007": { logs } } }).slice(3);
  assert.deepEqual(done([]), ["你提交并完成|human|past"]);
  assert.deepEqual(done(["1-claude.log", "1-codex.log"]), ["你提交并完成|human|past"]);
  assert.deepEqual(done(["1-claude.log", "1-codex.log", "1-tests.log"]), ["RelayTern 运行全量测试|codex|past|test", "你提交并完成|human|past"]);
  // 没走到的步骤里不预先画全量测试
  assert.ok(!steps(log(CREATE, claim("claude")), { status: "doing" }, { tests: {} }).some((s) => s.endsWith("test")));
});

test("全量测试的方块用中性灰，不用评审者的颜色，悬停写「RelayTern 运行全量测试」", () => {
  const events = JSON.stringify(log(...FIRST, pass("codex")));
  const line = ui.run(`A = ${JSON.stringify({ tests: { "T-007": { at: at(45), seconds: 120 } } })};
    relayLine(trailSteps(${events}, { key: "T-007", status: "approve" }), "compact")`);
  const [square] = has(line, "sq");
  assert.ok(cls(square).includes("l-test") && !cls(square).includes("l-codex"));
  assert.equal(has(line, "hit").filter((n) => n.title.startsWith("RelayTern 运行全量测试，通过，")).length, 1);
  assert.match(styles(html), /\.l-test \{ --lane: var\(--muted\); \}/);
  assert.match(styles(html), /\.node\.sq \{ border-radius: 2px; \}/);
});

// ---------- 画法 ----------

test("四条线固定顺序、都有名字，当前处理者加粗；每步悬停和整条线的读屏文字写明谁、做什么、几点、用时", () => {
  const events = JSON.stringify(log(...FIRST, fail("codex"), claim("claude")));
  for (const [size, names] of [["compact", ["你", "Claude", "Codex", "Antigravity"]], ["tiny", ["你", "CL", "CX", "AG"]]]) {
    const line = ui.run(`A = null; relayLine(trailSteps(${events}, { key: "T-007", status: "doing", owner: "claude", implementers: "claude" }), "${size}", "T-007")`);
    const lanes = has(line, "lane-name");
    assert.deepEqual(texts(lanes), names);
    assert.deepEqual(texts(lanes.filter((n) => cls(n).includes("cur"))), [names[1]]);
    assert.equal(line.role, "img");
    assert.match(line["aria-label"], /^T-007，接力线。你创建，.*；Codex 第 1 轮打回，[\d :-]+ 开始，用时 10 分；Claude 返工中，.*现在在这一步；.*你确认并提交（还没到）$/);
    const say = size === "tiny" ? line.title.split("\n") : has(line, "hit").map((n) => n.title);
    assert.equal(say.length, 6);
    assert.match(say[2], /^Codex 第 1 轮打回，.* 开始，用时 10 分$/);
    assert.equal(has(line, "back").length, 1);  // 红色空心圆只给打回和中断
    assert.equal(has(line, "here").length, 1);
    assert.equal(has(line, "guide").length, 4);
    assert.ok(has(line, "go").length && has(line, "to").length);
  }
  const css = styles(html);
  assert.match(css, /\.lane-name\.cur \{ font-weight: 600; \}/);
  assert.match(css, /path\.to \{[^}]*stroke-dasharray/);
  assert.doesNotMatch(css, /path\.go \{[^}]*dasharray/);
  assert.match(css, /\.node\.back \{[^}]*border: 2\.5px solid var\(--danger\); background: var\(--hole\)/);
  assert.match(css, /\.node\.here \{ box-shadow: [^}]*var\(--lane\)/);
});

test("线、中性灰方块、参考线和红圈在五套主题的各种底色上对比度至少 3:1", () => {
  const css = styles(html), colors = palettes(html), lines = {};
  for (const [, mode, body] of css.matchAll(/^  html(?:\[data-theme="(\w+)"\])? \{((?: --l-\w+: #[\da-f]{6};)+) \}$/gm))
    lines[mode || "dark"] = Object.fromEntries(Array.from(body.matchAll(/--(l-\w+): (#\w+);/g), ([, k, v]) => [k, v]));
  assert.deepEqual(Object.keys(lines), ["dark", "light", "contrast"]);
  for (const [mode, vars] of Object.entries(colors)) {
    const lane = lines[mode] || lines.dark;
    assert.deepEqual(Object.keys(lane), ["l-human", "l-claude", "l-codex", "l-agy"]);
    for (const [name, color] of Object.entries({ ...lane, muted: vars.muted, guide: vars["border-strong"], danger: vars.danger })) {
      for (const bg of ["bg", "sidebar", "card"]) {
        const a = luminance(color), b = luminance(vars[bg]), ratio = (Math.max(a, b) + .05) / (Math.min(a, b) + .05);
        assert.ok(ratio >= 3, [mode, name, bg, ratio.toFixed(2)].join(" "));
      }
    }
  }
});

test("右栏步骤下的时间不连在一起：放不下就隔着写，当前一步一定写，其余悬停可见", () => {
  const rows = [CREATE, claim("claude"), submit("claude"), take("codex")];
  for (let i = 0; i < 4; i++) rows.push(fail("codex"), claim("claude"), submit("claude"), take("codex"));
  let skipped = 0;
  for (const size of [14, 16, 18]) for (let n = 1; n <= rows.length; n++) {
    ui.root.dataset.size = String(size);
    const events = JSON.stringify(log(...rows.slice(0, n))), status = rows[n - 1][3];
    const line = ui.run(`A = null; relayLine(trailSteps(${events}, { key: "T-007", status: "${status}", implementers: "claude" }), "compact", "", RIGHT_WIDTH)`);
    const scale = size / 14, track = 292 - 12 - 72 * scale;  // 右栏在 1280px 宽时留给步骤的宽度
    for (const kind of ["step-time", "step-name"]) {
      const spans = has(line, kind).map((node) => {
        const width = [...ui.text(node)].reduce((sum, c) => sum + (c > "ÿ" ? 12 : 7), 0) * scale, left = /left:([\d.]+)%/.exec(node.style);
        const x = left ? left[1] / 100 * track : track - width;
        return [x, x + width];
      });
      spans.forEach(([x, end], i) => {
        assert.ok(end <= track + .01, `${kind} 超出右边 ${size} ${n}`);
        if (i) assert.ok(x > spans[i - 1][1], `${kind} 重叠 ${size} ${n}`);
      });
    }
    const past = has(line, "hit").filter((h) => /开始/.test(h.title)).length, shown = has(line, "step-time").length;
    assert.ok(shown >= 1);
    if (["doing", "reviewing"].includes(status)) assert.equal(has(line, "step-time").filter((t) => cls(t).includes("now")).length, 1);
    skipped += past - shown;
  }
  delete ui.root.dataset.size;
  assert.ok(skipped > 0);
});

// ---------- 任务页 ----------

const doneEvents = log(...FIRST, pass("codex"), DONE);
const tick = () => new Promise((resolve) => setImmediate(resolve));

const doneTasks = Array.from({ length: 74 }, (_, i) => ({ id: i + 1, key: "T-" + String(i + 1).padStart(3, "0"), title: "任务", status: "done", implementers: "claude" }));
const doneTrails = Object.fromEntries(doneTasks.map((t) => [t.key, doneEvents]));
function site(trails = () => ({ data: doneTrails, status: 200 })) {  // 打开页面时会读的接口；trails 可换成还没完成的请求
  return (url) => url === "/api/trails" ? trails()
    : url === "/api/state" ? { data: { project_name: "cgm", tasks: doneTasks, in_flight: null }, status: 200 }
    : url === "/api/hub/projects" ? { data: { detail: "没有" }, status: 404 }
    : url.startsWith("/api/chat/state") ? { data: { group: "cgm", groups: [], members: [] }, status: 200 }
    : { data: null, status: 200 };
}
const count = (board, url = "/api/trails") => board.calls.filter((c) => c[1] === url).length;
const doneRows = (board) => walk(board.boxes["task-groups"], (n) => n.tagName === "ARTICLE");

test("74 个已完成任务同时显示：正常打开页面加首条 hello 只发一次事件请求，每行都有接力线和用时；换分类不再请求", async () => {
  const board = page("#tasks/done", undefined, false);
  await board.boot(site());
  await board.message("hello");
  await board.elapse(2000);  // 等不到 hello 才用的定时器到点，也不再读
  assert.equal(count(board), 1);
  assert.equal(count(board, "/api/state"), 1);
  const rows = doneRows(board);
  assert.equal(rows.length, 74);
  for (const row of rows) {
    assert.equal(has(row, "tiny").length, 1);
    assert.match(ui.text(row), /用时 40 分$/);  // 第一次领取（第 10 分）到完成（第 50 分）
  }
  board.navigate("#tasks");
  board.navigate("#tasks/todo");
  board.navigate("#tasks/done");
  await board.flush();
  assert.equal(count(board), 1);
});

test("首次读取很慢时，首条 hello 也不会让它再读一次；期间真有 changed 才在读完后补读一次", async () => {
  for (const [changed, total] of [[false, 1], [true, 2]]) {
    const board = page("#tasks/done", undefined, false), waiting = [];
    await board.boot(site(() => new Promise((resolve) => waiting.push(resolve))));
    await board.message("hello");
    if (changed) await board.message("changed");
    assert.equal(count(board), 1);
    waiting.shift()({ data: doneTrails, status: 200 });
    await board.flush();
    assert.equal(count(board), total);
  }
});

test("收到 changed 后重新读取事件，接力线用新的数据", async () => {
  const board = page("#tasks/done", undefined, false);
  let trails = {};
  await board.boot(site(() => ({ data: trails, status: 200 })));
  await board.message("hello");
  assert.doesNotMatch(ui.text(doneRows(board)[0]), /用时 40 分/);
  trails = doneTrails;
  await board.message("changed");
  assert.equal(count(board), 2);
  assert.match(ui.text(doneRows(board)[0]), /用时 40 分$/);
});

test("断线重连后的 hello 会重新读取：浏览器自动重连，和被服务端拒绝后 5 秒重建连接", async () => {
  for (const closed of [false, true]) {
    const board = page("#tasks/done", undefined, false);
    await board.boot(site());
    await board.message("hello");
    await board.streamError(closed);
    const read = closed ? 2 : 1;  // 断线本身不读；被服务端拒绝时读一次，看是不是登录过期（T-134）
    assert.equal(count(board), read);
    await board.elapse(5000);
    assert.equal(board.sources.length, closed ? 2 : 1);
    await board.message("hello");
    assert.equal(count(board), read + 1);
  }
});

test("事件流连不上时页面照常加载：报错就马上读，一直没有回应就等 2 秒读；都只读一次", async () => {
  for (const fail of [(board) => board.streamError(true), (board) => board.streamError(), (board) => board.elapse(2000)]) {
    const board = page("#tasks/done", undefined, false);
    await board.boot(site());
    await fail(board);
    assert.equal(count(board), 1);
    assert.equal(doneRows(board).length, 74);
    await board.elapse(2000);
    await board.streamError();
    assert.equal(count(board), 1);
  }
});

test("不在任务页时不读事件；从别的页面进任务页补读一次；读不到时写明原因，任务照常列出", async () => {
  const board = page("", undefined, false), b = board.boxes;
  const tasks = [{ id: 1, key: "T-001", title: "一", status: "done" }];
  for (const data of [{ project_name: "cgm", tasks, in_flight: null }, null, null]) board.reply(data);
  await board.refreshPage();
  assert.ok(!board.calls.some((c) => c[1] === "/api/trails"));
  board.reply({ detail: "任务库忙" }, 500);
  board.navigate("#tasks/done");
  await tick();
  assert.equal(board.calls.filter((c) => c[1] === "/api/trails").length, 1);
  assert.match(ui.text(b["relay-legend"]), /读不到接力线：任务库忙/);
  assert.match(ui.text(b["task-groups"]), /T-001/);
});

test("在途是卡片加紧凑接力线；待领取和已阻塞是一行、不画接力线；已完成是小号接力线", () => {
  const board = page("#tasks"), b = board.boxes;
  const tasks = ["doing", "todo", "blocked", "done"].map((status, i) => ({ id: i + 1, key: "T-00" + (i + 1), title: "任务", status, implementers: "claude" }));
  board.run(`TRAILS = ${JSON.stringify({ "T-001": log(CREATE, claim("claude")), "T-002": log(CREATE), "T-003": log(CREATE), "T-004": doneEvents })}`);
  board.renderState({ project_name: "cgm", tasks, in_flight: tasks[0] }, null);
  const rows = walk(b["task-groups"], (n) => n.tagName === "ARTICLE");
  assert.deepEqual(rows.map((n) => n.className), ["panel task-card", "trow", "trow", "trow done"]);
  assert.deepEqual(rows.map((n) => has(n, "relay").map((r) => r.className)), [["relay compact"], [], [], ["relay tiny"]]);
});

test("有接力线就有图例：单独打开「已完成」时也有，只看待领取或已阻塞时没有", () => {
  const board = page("#tasks/done"), legend = () => board.text(board.boxes["relay-legend"]);
  const tasks = ["todo", "blocked", "done"].map((status, i) => ({ id: i + 1, key: "T-00" + (i + 1), title: "任务", status }));
  board.renderState({ project_name: "cgm", tasks, in_flight: null }, null);
  for (const word of ["你", "CL Claude", "CX Codex", "AG Antigravity", "打回或中断", "全量测试（RelayTern 运行）", "还没走到"]) assert.ok(legend().includes(word), word);
  for (const [hash, shown] of [["#tasks/todo", false], ["#tasks/blocked", false], ["#tasks", true], ["#tasks/T-003", true], ["#tasks/T-001", false], ["#tasks/done", true]]) {
    board.navigate(hash);
    assert.equal(legend() !== "", shown, hash);
  }
});

test("右栏当前任务用接力线代替六段阶段条，写第几段", () => {
  const board = page();
  board.show("reviewing", null);
  board.run(`D = ${JSON.stringify({ task: { id: 7 }, events: log(...FIRST), notes: [] })}; render()`);
  assert.match(board.text(board.boxes.task), /^第 3 \/ 4 段/);
  assert.equal(has(board.boxes.task, "compact").length, 1);
  assert.doesNotMatch(html, /class: "stages"|ol\.stages/);
});

test("新建任务预览随实现者和评审者变化，全是虚线，不画全量测试", () => {
  const board = page("#tasks"), b = board.boxes, plan = b["nt-plan"];
  function choose(impl, reviewer) {
    b["nt-impl"].value = impl;
    b["nt-reviewer"].value = reviewer;
    b["nt-reviewer"].onchange();
    return has(plan, "hit").map((n) => n.title);
  }
  assert.deepEqual(choose("claude", "codex"), ["你创建（还没到）", "Claude 实现（还没到）", "Codex 评审（还没到）", "你确认并提交（还没到）"]);
  assert.equal(has(plan, "go").length, 0);
  assert.equal(has(plan, "sq").length, 0);
  assert.deepEqual(choose("codex", "claude").slice(1, 3), ["Codex 实现（还没到）", "Claude 评审（还没到）"]);
  assert.equal(choose("codex", "auto")[2], "Claude 评审（自动挑选）（还没到）");
  assert.match(board.text(plan), /评审者自动挑选，这里先按 Claude 画/);
  assert.equal(choose("claude", "auto")[2], "Codex 评审（自动挑选）（还没到）");
});

// ---------- 任务详情 ----------

test("竖向接力线每步写谁、做了什么、几点、用时；说明取笔记或评审结论的第一行，没有就不写；内容按纯文本", () => {
  const evil = "<img src=x onerror=alert(1)>";
  const events = log(...FIRST, fail("codex"), claim("claude"), submit("claude"), take("codex"), pass("codex"));
  const notes = [["summary", "claude", "## 改了接口\n第二行"], ["summary", "codex", "不通过"], ["finding", "codex", "\n- 缺测试\n- 还有"],
    ["summary", "claude", evil], ["summary", "codex", "可以"]].map(([kind, agent, body]) => ({ kind, agent, body, created_at: at(1) }));
  const board = page();
  board.run(`renderDetail(${JSON.stringify({ task: { id: 7, key: "T-007", title: "测试", status: "approve", implementers: "claude" }, events, notes })})`);
  const box = board.boxes["d-events"], rows = walk(box, (n) => n.tagName === "LI");
  const heads = rows.map((r) => ui.text(has(r, "vstep")[0] || r)), says = rows.map((r) => texts(walk(r, (n) => n.tagName === "P")));
  assert.equal(rows.length, 6);
  assert.match(heads[1], /^Claude 首次实现.*\d\d:\d\d · 用时 10 分$/);
  assert.match(heads[2], /^Codex 第 1 轮打回.* · 用时 10 分$/);
  assert.match(heads[5], /^等你确认.* · 进行中$/);
  assert.deepEqual(says, [[], ["改了接口"], ["缺测试"], [evil], ["可以"], []]);
  assert.equal(rows[5]["aria-current"], "step");
  assert.deepEqual(texts(has(box, "lane")), ["你", "CL", "CX", "AG"]);
  assert.match(ui.text(rows[2]), /待评审 → 评审中 → 待领取 · claim、review_fail$/);  // V5 时间线里的状态和事件名仍保留
  board.run(`renderDetail(${JSON.stringify({ task: { id: 8, key: "T-008", title: "空", status: "todo" }, events: [], notes: [] })})`);
  assert.equal(ui.text(box), "暂无事件");
});

test("功能对照表 T、K、D 开头的功能都还在（A、T 的其余几项见 test_v5_right.js）", () => {
  const rows = {
    T05: /relayLine\(steps, "compact", f\.key, relayRoom\)/, T06: /class: "hit", title: stepSay\(x\)/, T14: /"test_fail"/,
    K01: /id="nt-toggle"/, K02: /id="task-nav"/, K03: /#tasks\\\/T-/, K04: /disclosure\(label, items\.length, content\)/, K05: /<input id="nt-title"/, K06: /<textarea id="nt-spec"/,
    K07: /const TEMPLATES = \[/, K08: /<select id="nt-impl">/, K09: /<select id="nt-reviewer">/, K10: /id="nt-impl-usage"[\s\S]*id="nt-reviewer-usage"/, K11: /function usageOptions\(/,
    K12: /Antigravity（待安全重测）/, K13: /创建后自动开工/, K14: /id="nt-submit">创建任务</, K15: /勾选后，自动流转开启/, K16: /failText\("创建失败", err\)/, K17: /nexus:v5:create:/, K18: /reviewer\.value === who/,
    K19: /class: "task-key"/, K20: /class: "task-title", title: "查看交接包"/, K21: /class: "tag" \}, stage\[1\]/, K22: /class: "tag stale"/, K23: /篡改（已恢复）/, K24: /"有未提交改动"/,
    K25: /持有：\$\{[^`]*实现：\$\{/, K26: /title: "实现者", value/, K27: /title: "评审者", value/, K28: /function startInfo\(/, K29: /由 \$\{agentMeta\(agent\)\.label\} 自动开工/, K30: /取消自动开工/,
    K31: /自动 \$\{t\.rounds\} \/ \$\{A\.max_rounds\} 轮/, K32: /\/api\/auto\/logs\//, K33: /已暂停：\$\{t\.paused\}/, K34: /等待 \$\{w\.agent\}/, K35: /"清理日志"/, K36: /<dialog id="clean-dialog"/,
    K37: /"暂无"/, K38: /读不到自动流转：/, K40: /settingRow\("日志目录"/,
    D01: /id="d-title"[\s\S]*"实现者：" \+[\s\S]*"评审者：" \+/, D02: /"base_commit：" \+[\s\S]*"完成提交：" \+/, D03: /put\(\$\("d-actions"\), taskActions\(t, false\)/, D04: /<pre id="d-spec"/,
    D05: /id="d-notes"/, D06: /\["events", "事件时间线"\]/, D07: /\["packet", "交接包原文"\]/, D08: /id="d-close"/, D09: /async function refreshDetail\(/,
  };
  for (const [id, re] of Object.entries(rows)) assert.match(html, re, id);
  // 任务行和卡片上都能看到标题、标签、换人和操作
  const board = page("#tasks"), b = board.boxes;
  const tasks = [["todo", { has_wip: true }], ["done", { tamper: true, tamper_recovered: true }]].map(([status, more], i) => ({ id: i + 1, key: "T-00" + (i + 1), title: "任务" + i, status, ...more }));
  board.renderState({ project_name: "cgm", tasks, in_flight: null }, { owner: true, max_rounds: 3, enabled: true, starts: { "T-001": null },
    assignments: { "T-001": { implementer: "claude", reviewer: "auto", can_implement: true, can_review: true } },
    tasks: { "T-002": { rounds: 2, done: true, logs: ["1-claude.log"] } } });
  const [todo, done] = walk(b["task-groups"], (n) => n.tagName === "ARTICLE");
  for (const word of ["T-001", "任务0", "有未提交改动", "持有：无", "实现者", "评审者", "未勾选自动开工", "复制指令", "由 Claude 自动开工", "阻塞"]) assert.ok(ui.text(todo).includes(word), word);
  for (const word of ["T-002", "篡改（已恢复）", "自动 2 轮", "1-claude.log", "复制指令"]) assert.ok(ui.text(done).includes(word), word);
  // K39 已完成的收在「已完成」分组里，写明数量，默认折叠
  const [fold] = walk(b["task-groups"], (n) => n["aria-controls"] === "tasks-done"), [list] = walk(b["task-groups"], (n) => n.id === "tasks-done");
  assert.equal(ui.text(fold), "已完成 1");
  assert.ok(fold["aria-expanded"] === "false" && list.hidden);
});
