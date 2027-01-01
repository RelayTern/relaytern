"use strict";
const { test } = require("node:test");
const assert = require("node:assert/strict");
const { html, chat, page, storage, styles } = require("./v5_dom");

test("主导航常驻，三栏宽度和收起后的列宽", () => {
  const tabs = html.match(/<nav class="tabs"[\s\S]*?<\/nav>/)[0];
  assert.deepEqual([...tabs.matchAll(/id="tab-(\w+)"/g)].map(m => m[1]), ["workbench", "tasks", "git", "security", "projects"]);
  assert.doesNotMatch(html, /class="rail"|<a [^>]*aria-disabled/);
  const css = styles(html);
  assert.match(css, /\.app \{ --lw: 220px; --rw: 340px;[^}]*grid-template-columns: var\(--lw\) minmax\(520px, 1fr\) var\(--rw\);/);
  assert.match(css, /#workbench \{[^}]*padding: 12px 10px 0/);
  assert.match(css, /#chat \{[^}]*width: 100%; border: 0/);
  // 按 CSS 里的网格定义和中栏内边距计算群聊区宽度：三种宽度下固定列加最小中栏不超过窗口（不出横向滚动条），1440 时不少于 860
  const [, left, right, min] = css.match(/\.app \{ --lw: (\d+)px; --rw: (\d+)px;[^}]*minmax\((\d+)px, 1fr\)/).map(Number);
  const wide = css.slice(css.search(/@media \(min-width: 1200px\) \{\s*\.app \{/));
  const folded = Number(wide.match(/\.app\.left-collapsed \{ --lw: (\d+)px; \}/)[1]);
  const foldedRight = Number(wide.match(/\.app\.right-collapsed \{ --rw: (\d+)px; \}/)[1]);
  const gutterLeft = Number(wide.match(/\.app\.left-collapsed > main:not\(#review-view\) \{ margin-left: (\d+)px; \}/)[1]);
  const gutterRight = Number(wide.match(/\.app\.right-collapsed > #workbench \{ margin-right: (\d+)px; \}/)[1]);
  const padX = 2 * Number(css.match(/#workbench \{[^}]*padding: \d+px (\d+)px/)[1]);
  assert.deepEqual([left, min, right, folded, foldedRight], [220, 520, 340, 0, 0]);
  for (const width of [1280, 1440, 1920]) {
    assert.ok(left + min + right <= width, width);
    const chatWidth = width - left - right - padX;
    assert.ok(chatWidth >= (width === 1440 ? 860 : min - padX), `${width}: ${chatWidth}`);
    // 收起任一栏后群聊区占满腾出的宽度（只扣把手的留白）
    assert.ok(width - left - foldedRight - gutterRight - padX > chatWidth + right - 40);
    assert.ok(width - folded - gutterLeft - right - padX > chatWidth + left - 40);
  }
  assert.match(css, /@media \(max-width: 1199\.98px\) \{[^}]*\}\s*\.app \{ flex: none; grid-template-columns: minmax\(0, 1fr\); \}/);
  assert.match(css, /\.st\.idle \{ color: var\(--muted\)/);
  assert.match(css, /\.step-name\.now \{ color: var\(--heading\); font-weight: 600; \}/);  // T-077：阶段条换成接力线
  // 数字用等宽数字：body 上最后生效的是 font-variant-numeric（font 简写会把它重置，所以必须写在简写之后）
  for (const source of [html, chat]) {
    const body = [...styles(source).matchAll(/(?:^|[\s,}])body \{([^}]*)\}/g)].map(m => m[1]).join(";");
    const decls = [...body.matchAll(/(?:^|[;{\s])(font|font-variant-numeric):\s*([^;]+)/g)].map(m => m[1] + ":" + m[2].trim());
    assert.equal(decls.at(-1), "font-variant-numeric:tabular-nums", decls.join(" | "));
  }
});

test("右栏单列：当前任务、Agent 状态、Git、模型与指标依次排列", () => {
  const right = html.match(/<div id="project-info" class="rcol">([\s\S]*?)<\/section>/)[1];
  assert.deepEqual([...right.matchAll(/<h2 class="h">([^<]+)/g)].map(m => m[1].trim()), ["当前任务", "Agent 状态", "Git 交付", "模型与指标"]);
  assert.match(right, /<h2 class="h">模型与指标[^]*?<div id="models"><\/div><div id="metrics"><\/div><\/div>/);
  assert.match(styles(html), /\.rcol \{ display: flex; flex-direction: column;/);
  const ui = page();
  assert.match(ui.text(ui.boxes.metrics), /已完成任务.*评审意见.*自动轮数/);
});

test("顶栏停下原因、开关和立即停止确认", async () => {
  const { boxes: b, text, show, calls, reply } = page();
  show("review", { halt: "保护路径变动", runs: 3, daily_runs: 10 });
  assert.match(b["pill-auto"].className, /paused/);
  assert.equal(text(b["pill-auto"]), "保护路径变动");  // 停下的原因替换今日次数
  assert.match(text(b["auto-panel"]), /今日 3 次.*保护路径变动/);
  reply();
  await b["auto-switch"].click();
  show("review", { enabled: true });
  reply();
  await b["auto-switch"].click();
  b["auto-stop"].click();
  b["stop-cancel"].click();
  assert.equal(calls.length, 2);
  b["auto-stop"].click();
  assert.ok(b["stop-dialog"].open);
  reply();
  await b["stop-ok"].click();
  assert.deepEqual(calls.map(c => c[1]), ["/api/auto/on", "/api/auto/off", "/api/auto/stop"]);
});

test("运行卡片不依赖是否已领取，按秒更新并链接当前项目日志", () => {
  const ui = page("", undefined, true, undefined, "/p/demo/"), b = ui.boxes;
  for (const [role, agent, label, log] of [["first", "claude", "Claude · 首次实现", "claude"],
      ["implement", "codex", "Codex · 返工实现", "codex"], ["review", "claude", "Claude · 评审", "claude"],
      ["test", "nexus", "RelayTern · 测试", "tests"]]) {
    ui.show(null, { running: { task: "T-003", agent, role, since: "1970-01-01T00:00:00Z", round: 2 } });
    assert.ok(b["run-job"].textContent.includes(label));
    assert.equal(b["run-log"].href, "/p/demo/api/auto/logs/T-003/2-" + log + ".log");
    ui.run("updateClock(59000)");
    assert.match(b["run-time"].textContent, /59 秒/);
    ui.run("updateClock(60000)");
    assert.match(b["run-time"].textContent, /1 分 0 秒/);
  }
  assert.match(html, /setInterval\(updateClock, 1000\)/);
  ui.show(null);
  assert.ok(b.running.hidden);
  assert.doesNotMatch(ui.text(b.metrics), /—/);
});

test("子项目汇总总入口和运行项目，单项读取失败不遮挡任务直达", async () => {
  const ui = page("", undefined, false, undefined, "/p/demo/"), box = ui.boxes.attention;
  ui.show(null, {}, ui.push, "demo");
  assert.equal(ui.text(box), "待你处理没有等你处理的事");
  ui.show("approve", {}, ui.push, "demo");
  ui.reply({ tasks: [] });
  ui.reply({ tasks: {}, interrupted: "T-010", halt: "超过上限" });
  ui.reply({ error: "未响应" }, 503);
  ui.reply({ tasks: {} });
  ui.reply({ tasks: [] });
  ui.reply({ tasks: { "T-002": { paused: "评审失败" }, "T-003": { paused: "旧记录", done: true } } });
  await ui.run('H = {hub:{name:"cgm"}, projects:["demo","bad","good","off"].map(name => ({name,status:name==="off"?"stopped":"running"}))}; loadAttention()');
  assert.deepEqual(ui.calls.map(c => c[1]), ["", "/p/bad", "/p/good"].flatMap(p => [p + "/api/state", p + "/api/auto/state"]));
  const summary = ui.text(box);
  for (const row of ["demo · T-007 · 待人工确认", "cgm · T-010 · 已中断", "自动流转停下 · 超过上限", "bad · 读取失败 · 未响应", "good · T-002 · 已暂停 · 评审失败"])
    assert.ok(summary.includes(row), summary);
  assert.doesNotMatch(summary, /旧记录/);
  assert.deepEqual(Array.from(box.children).slice(1).map(r => r.children[1].href).sort(),
    ["/p/demo/#tasks/T-007", "/#tasks/T-010", "/#settings", "/p/bad/#settings", "/p/good/#tasks/T-002"].sort());
  ui.navigate("#tasks/T-007");
  assert.match(ui.text(ui.boxes["task-groups"]), /T-007/);
  assert.doesNotMatch(ui.text(ui.boxes["task-groups"]), /T-006/);
});

test("按项目记住分工与自动开工，存储拒绝或无效值使用默认值", () => {
  const store = storage(), { boxes: b } = page("#tasks", store);
  b["nt-impl"].value = "codex";
  b["nt-reviewer"].value = "claude";
  b["nt-auto"].check();
  const saved = page("#tasks", store).boxes;
  assert.deepEqual([saved["nt-impl"].value, saved["nt-reviewer"].value, saved["nt-auto"].checked], ["codex", "claude", true]);
  assert.ok(!page("#tasks", store, true, undefined, "/p/b/").boxes["nt-auto"].checked);
  const fail = () => { throw Error("拒绝存储"); };
  for (const getItem of [fail, () => "bad", () => '{"implementer":"codex","reviewer":"agy","auto_start":true}']) {
    const fields = page("#tasks", { getItem, setItem: fail }).boxes;
    assert.ok(!fields["nt-auto"].checked);
    fields["nt-auto"].check();
  }
});

test("通用群使用本群成员和用量，仅接收当前 iframe 的同源消息", async () => {
  const ui = page(), b = ui.boxes;
  const groups = [{ kind: "project", id: "main" }, { kind: "general", id: "g" }];
  ui.reply({ project: "demo", groups, group: "g", members: [{ key: "a", name: "成员甲", image: "none" }, { key: "b", name: "成员乙", image: "arg" }] });
  await ui.loadChat("g");
  assert.ok(b["project-info"].hidden && !b["group-info"].hidden);
  const msg = origin => ui.run('window.onmessage({source:$("chat").contentWindow, origin:'+origin+', data:{type:"nexus-usage",group:"g",sum:{a:55}}})');
  ui.run('$("chat").contentWindow = {}');
  msg('"wrong"');
  assert.doesNotMatch(ui.text(b["group-info"]), /55/);
  msg("location.origin");
  assert.match(ui.text(b["group-info"]), /成员甲 · 看不到图 · 55 tokens.*成员乙 · 可看图/);
  ui.reply({ project: "demo", groups, group: "main", members: [] });
  await ui.loadChat("main");
  assert.ok(!b["project-info"].hidden && b["group-info"].hidden);
  // 独立页和嵌入页用同一个标题行：搜索、AI 连续发言计数、暂停、停止、删除群依次排在里面
  const tools = chat.match(/id="chat-tools"[\s\S]*?id="delgroup"/)[0];
  assert.deepEqual([...tools.matchAll(/id="([\w-]+)"/g)].map(m => m[1]), ["chat-tools", "search", "pill-streak", "streak", "pips", "pause", "stop", "delgroup"]);
  for (const agent of ["claude", "codex", "agy"]) for (const suffix of ["fg", "bg"])
    assert.ok(chat.match(/const FACE = .+/)[0].includes("var(--" + agent + "-" + suffix + ")"));
});

test("嵌入工具栏沿用独立群聊按钮，搜索只过滤消息，暂停和停止发给当前群", async () => {
  const vm = require("node:vm");
  const script = chat.slice(chat.indexOf("<script>") + 8, chat.indexOf("// ---------- 事件流 ----------"));
  for (const embed of [true, false]) {
    const calls = [], ids = {}, messages = [];
    function element(id) {
      const classes = new Set();
      return ids[id] ||= { id, children: [], dataset: {}, style: { setProperty() {} },
        append(...items) { this.children.push(...items); }, replaceChildren(...items) { this.children = items; },
        classList: { contains: name => classes.has(name), toggle: (name, on) => on ? classes.add(name) : classes.delete(name) },
        addEventListener(k, fn) { this["on"+k] = fn; } };
    }
    const window = { addEventListener() {} };
    window.parent = embed ? { postMessage(data) { messages.push(data); } } : window;
    const rows = [element("one"), element("two")];
    rows[0].dataset.text = "苹果";
    rows[1].dataset.text = "梨";
    const document = { body: element("body"), documentElement: element("html"), getElementById: element, querySelector: element,
      querySelectorAll: selector => selector === "#log > .msg" ? rows : [] };
    const context = vm.createContext({ document, window, URLSearchParams, AbortSignal, navigator: {},
      location: { search: "?group=g&embed=" + Number(embed), pathname: "/p/demo/chat" },
      fetch: async (path, opts) => { calls.push([path, opts.method]); return {ok:true,json:async () => ({})}; } });
    vm.runInContext(script + '\nrefresh = () => {}; S = {group:"g",kind:"general",members:[]};', context);
    await ids.pause.onclick();
    await ids.stop.onclick();
    assert.deepEqual(calls, [["/p/demo/api/chat/pause?group=g","POST"],["/p/demo/api/chat/stop?group=g","POST"]]);
    ids.search.value = "梨";
    ids.search.oninput();
    assert.deepEqual(rows.map(r => r.classList.contains("hidden")), [true,false]);
    vm.runInContext('all = [{from:"a",timestamp:Date.now(),usage:{input_tokens:4, output_tokens:7}}]; renderUsage();', context);
    assert.equal(messages.length, Number(embed));
    if (embed) assert.equal(messages[0].sum.a, 11);
  }
});
