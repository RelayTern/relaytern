// node --test tests/test_v5_config.js
// T-079：自动流转已配置、未配置、读取失败三种状态在设置页、项目页、任务页怎么显示；日志目录；页面不新增修改受保护文件的入口；
// 两页没有遗留的旧样式；功能对照表 S、P、E 开头的功能都还在，对照表 333 项里除已删除的 E37 外都有检查。
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const fs = require("node:fs");
const path = require("node:path");
const { html, chat, page, storage, styles } = require("./v5_dom");

const NONE = "未配置自动流转";
const global = { runs: 12, limit: 50, problem: "", file: "D:\\data\\limits.toml", project_runs: 2,
  agents: { claude: [], codex: [{ project: "demo", task: "T-012" }], agy: [] } };
const ON = { enabled: true, owner: true, halt: "", tasks: {}, runs: 2, daily_runs: 27, max_rounds: 4, dir: "D:\\data\\auto-runs\\cgm", global };
// 未配置时接口仍返回默认的 12 次和 3 轮，页面不能把它们当成配置写出来
const OFF = { ...ON, enabled: false, halt: NONE, daily_runs: 12, max_rounds: 3 };
const TODO = { id: 1, key: "T-001", title: "一", status: "todo" };
const state = { project_name: "cgm", project: "F:\\CGM", tasks: [TODO], agents: [], in_flight: null };

function find(node, match) {
  return typeof node === "string" ? [] : (match(node) ? [node] : []).concat(Array.from(node.children).flatMap((n) => find(n, match)));
}
const tags = (node, ...names) => find(node, (n) => names.includes(n.tagName));
const has = (node, name) => find(node, (n) => String(n.className || "").split(" ").includes(name));

function settings(auto, error = "") {
  const ui = page("#settings");
  ui.run(`ERR.auto = ${JSON.stringify(error)}`);
  ui.renderState(state, auto);
  const box = tags(ui.boxes["settings-sections"], "SECTION").find((n) => ui.text(n).startsWith("自动流转"));
  const row = (label) => has(box, "setting-row").find((n) => ui.text(n.children[0]) === label);
  return { ...ui, box, row, value: (label) => ui.text(row(label).children[1]), toggle: tags(box, "BUTTON").find((b) => b.role === "switch"),
    button: (label) => tags(box, "BUTTON").find((b) => ui.text(b) === label) };
}

// ---------- 设置页 ----------

test("设置页 · 已配置：开关、次数、上限和分工用实际值，没有配置方法", () => {
  const ui = settings(ON), t = ui.text(ui.box);
  assert.deepEqual([ui.toggle["aria-checked"], ui.toggle["aria-disabled"]], ["true", "false"]);
  assert.match(t, /已开启.*重启前只能手动开启/);
  assert.equal(ui.value("所有项目合计"), "今日 12 / 50 次");
  assert.equal(ui.value("本项目"), "今日 2 次，上限 27 次");
  assert.equal(ui.value("三家现在在做"), "Claude：空闲Codex：正在 demo T-012Antigravity：空闲");
  assert.equal(ui.value("本项目每天最多调用"), "daily_runs = 27");
  assert.equal(ui.value("每个任务最多自动轮数"), "max_rounds = 4");
  for (const label of ["评审方顺序", "单次调用超时"]) assert.equal(ui.value(label), "见 .nexus/auto.toml");
  assert.match(ui.value("所有项目每天最多调用"), /^daily_runs_total = 50由你手工编辑 D:\\data\\limits\.toml/);
  assert.doesNotMatch(t, /未配置|还没有配置|怎么开始用/);
  const stopped = settings({ ...ON, enabled: false, halt: "受保护文件有改动", owner: false });
  assert.match(stopped.text(stopped.box), /已关闭.*另一个看板实例正在负责自动流转.*受保护文件有改动/);
  const from = settings({ ...ON, rules: { commit: "a1b2c3d4e5f6".padEnd(40, "0"), notes: [".nexus/auto.toml 有未提交改动"] } });  // T-099
  assert.equal(from.value("配置来自"), "提交 a1b2c3d4e5f6读取时 .nexus/auto.toml 有未提交改动");
  const broken = settings({ ...ON, start_error: "读不了 .nexus/auto.toml" });  // 文件坏了不算未配置
  assert.match(broken.text(broken.box), /读不了 \.nexus\/auto\.toml/);
  assert.doesNotMatch(broken.text(broken.box), /还没有配置/);
});

test("设置页 · 未配置：写明影响和四步配置方法，各项上限写「还没有配置」，不写接口给的默认值", () => {
  for (const auto of [OFF, { ...OFF, halt: "", start_error: NONE }]) {
    const ui = settings(auto), t = ui.text(ui.box);
    assert.deepEqual([ui.toggle["aria-checked"], ui.toggle["aria-disabled"], ui.button("立即停止")["aria-disabled"]], ["false", "true", "true"]);
    ui.toggle.click();
    ui.button("立即停止").click();
    assert.deepEqual(ui.calls, []);
    assert.ok(!ui.boxes["stop-dialog"].open);
    assert.match(t, /没有找到 \.nexus\/auto\.toml。这不是错误：不会调起任何 CLI，任务可以照常手动开工/);
    const steps = tags(ui.box, "LI").map(ui.text);
    assert.equal(steps.length, 4);
    for (const [i, re] of [/templates\/auto\.toml.*templates\/auto\/.*复制到.*\.nexus\//, /每天次数.*轮数.*评审顺序/, /由你提交/, /不用重启看板/].entries()) assert.match(steps[i], re);
    for (const label of ["本项目每天最多调用", "每个任务最多自动轮数", "评审方顺序", "单次调用超时"]) assert.equal(ui.value(label), "还没有配置", label);
    assert.equal(ui.value("本项目"), "今日 2 次");
    assert.match(ui.value("所有项目每天最多调用"), /daily_runs_total = 50/);  // 所有项目共用的上限和本项目有没有配置无关
    assert.doesNotMatch(t, /daily_runs = |max_rounds = |见 \.nexus\/auto\.toml/);
    assert.equal(has(ui.box, "err").filter((n) => ui.text(n)).length, 0);  // 不是错误，不用红字
  }
});

test("设置页 · 未配置：文件放好后点「放好了，开启」用现有接口重试，还没放好就写明原因；模板路径可以复制", async () => {
  const ui = settings(OFF);
  ui.reply({ error: NONE }, 409);
  await ui.button("放好了，开启").click();
  assert.deepEqual(ui.calls, [["POST", "/api/auto/on", {}]]);
  assert.ok(ui.text(ui.box).includes("自动流转：" + NONE));
  ui.reply();
  await ui.button("放好了，开启").click();
  assert.deepEqual(ui.calls.at(-1), ["POST", "/api/auto/on", {}]);
  assert.equal(ui.boxes.toast.textContent, "已开启自动流转");
  await ui.button("复制模板路径").click();
  ui.run(`H = { hub: { name: "cgm", path: "F:\\\\CGM" }, projects: [] }; renderSettings()`);  // 知道 Nexus 目录在哪时复制完整路径
  await ui.button("复制模板路径").click();
  assert.deepEqual(ui.copied, ["templates/auto.toml", "F:\\CGM\\templates\\auto.toml"]);
});

test("设置页 · 读取失败：写明原因，不当成未配置，没有开关", () => {
  const ui = settings(null, "任务库忙"), t = ui.text(ui.box);
  assert.match(t, /加载自动流转状态失败：任务库忙/);
  assert.doesNotMatch(t, /还没有配置|未配置|怎么开始用|运行记录|undefined|null/);
  assert.equal(ui.toggle, undefined);
  for (const label of ["本项目每天最多调用", "每个任务最多自动轮数", "评审方顺序", "单次调用超时"]) assert.equal(ui.value(label), "见 .nexus/auto.toml");
});

test("设置页：运行日志目录显示并可以复制，接口没有返回时不显示这一行", async () => {
  for (const auto of [ON, OFF]) {
    const ui = settings(auto);
    assert.equal(ui.value("日志目录"), ON.dir);
    await ui.buttons(ui.row("日志目录"))[0].click();
    assert.deepEqual(ui.copied, [ON.dir]);
    assert.deepEqual(ui.calls, []);
  }
  for (const dir of [undefined, null, ""]) {
    const ui = settings({ ...ON, dir });
    assert.equal(ui.row("日志目录"), undefined);
    assert.doesNotMatch(ui.text(ui.box), /运行记录|日志目录/);
  }
});

test("外观里六种主题每个都有缩略图", () => {
  const ui = settings(ON), options = has(ui.boxes["settings-sections"], "theme-options")[0];
  assert.deepEqual(Array.from(options.children, (b) => b.value), ["light", "dark", "midnight", "cyber", "contrast", "system"]);
  for (const b of options.children) assert.equal(has(b, "mini-board")[0].children.length, 3, b.value);
});

test("地址 #settings/auto 直达「自动流转」一节，不留在地址里", () => {
  const ui = page("#settings/auto");
  assert.equal(ui.location.hash, "#settings");
  assert.ok(!ui.boxes["settings-view"].hidden);
  let shown = "";
  for (const n of tags(ui.boxes["settings-sections"], "SECTION")) n.scrollIntoView = () => { shown = ui.text(n); };
  ui.navigate("#settings");  // 换地址后浏览器触发的 hashchange
  assert.match(shown, /^自动流转/);
  ui.navigate("#tasks");
  shown = "";
  ui.navigate("#settings/auto");  // 已经打开的页面里改地址
  assert.equal(ui.location.hash, "#settings");
  ui.navigate("#settings");
  assert.match(shown, /^自动流转/);
});

// ---------- 项目页 ----------

const PROJECTS = ["none", "on", "halted", "bad"].map((name) => ({ name, path: "F:\\" + name, status: "running", label: "运行中", reason: "" }))
  .concat([{ name: "off", path: "F:\\off", status: "stopped", label: "已停止", reason: "已退出", log: [] }]);
const REMOTE = { none: OFF, on: ON, halted: { ...ON, enabled: false, halt: "受保护文件有改动" } };

const others = (url) => url.endsWith("/api/state") ? state : url.includes("/api/chat/state") ? { group: "main", groups: [], members: [] } : {};

async function projects(auto, { pathname, error = "", hub = { hub: { name: "cgm", path: "F:\\CGM" }, projects: PROJECTS } } = {}) {
  const ui = page("", undefined, false, undefined, pathname);
  await ui.boot(async (url) => {
    const name = /^\/p\/([a-z]+)\//.exec(url)?.[1] || "", mine = name === (/^\/p\/([a-z]+)\//.exec(pathname)?.[1] || "");
    if (url.startsWith("/api/hub/")) return hub ? { data: hub, status: 200 } : { data: {}, status: 404 };
    if (url.endsWith("/api/auto/state")) {
      const data = mine ? auto : name ? REMOTE[name] : ON;
      return data ? { data, status: 200 } : { data: { error: mine ? error : "没有回应" }, status: 500 };
    }
    return { data: others(url), status: 200 };
  });
  await ui.message("hello");
  ui.navigate("#projects");
  await ui.flush();
  const rows = has(ui.boxes["projects-panel"], "hub-row");
  return { ...ui, rows, line: (i) => { const [n] = has(rows[i], "hub-auto"); return n && ui.text(n); }, link: (i) => tags(rows[i], "A").map((a) => [ui.text(a), a.href]) };
}

test("项目页：已配置、未配置、停下、读取失败各写一行；没在运行的不写；「怎么配置」通到对应项目的设置", async () => {
  const ui = await projects(ON);
  assert.deepEqual(ui.rows.map((_, i) => ui.line(i)), ["自动流转已开启 · 今日 2 次", NONE + "不会调起任何 CLI，任务由你手动开工怎么配置",
    "自动流转已开启 · 今日 2 次", "自动流转已关闭 · 今日 2 次受保护文件有改动", "读不到自动流转：没有回应", undefined]);
  assert.deepEqual(ui.rows.map((_, i) => ui.link(i)), [[], [["怎么配置", "/p/none/#settings/auto"]], [], [], [], []]);
  assert.deepEqual(ui.calls.filter((c) => c[0] !== "GET"), []);  // 只显示状态，不能在这里开关
  assert.deepEqual(find(ui.boxes["projects-panel"], (n) => n.role === "switch" || n.tagName === "INPUT"), []);
});

test("项目页：当前项目自己未配置或读取失败；「怎么配置」直接到本页的设置", async () => {
  const none = await projects(OFF);
  assert.equal(none.line(0), NONE + "不会调起任何 CLI，任务由你手动开工怎么配置");
  tags(none.rows[0], "A")[0].click();
  assert.equal(none.location.hash, "#settings");
  assert.equal((await projects(null, { error: "任务库忙" })).line(0), "读不到自动流转：任务库忙");
  // 在子项目页面里：本项目用自己的状态，总入口和其他项目另外读
  const sub = await projects(OFF, { pathname: "/p/none/" });
  assert.deepEqual([sub.line(0), sub.line(1)], ["自动流转已开启 · 今日 2 次", NONE + "不会调起任何 CLI，任务由你手动开工怎么配置"]);
  assert.deepEqual(sub.link(1), [["怎么配置", "#settings"]]);
  // 单独运行的看板没有项目列表，只写自己
  assert.equal((await projects(OFF, { hub: null })).rows.length, 1);
});

test("项目页：有项目启动中时每 2 秒重读列表，读得慢的项目这一轮没读完就不重复请求", async () => {
  const ui = page("", undefined, false);
  let release;
  const slow = new Promise((resolve) => { release = resolve; });
  const hub = { hub: { name: "cgm", path: "F:\\CGM" }, projects: [PROJECTS[1], { name: "new", path: "F:\\new", status: "starting", label: "启动中", reason: "" }] };
  await ui.boot(async (url) => {
    if (url === "/p/on/api/auto/state") await slow;
    return { data: url.startsWith("/api/hub/") ? hub : url.endsWith("/auto/state") ? ON : others(url), status: 200 };
  });
  const asked = () => ui.calls.filter((c) => c[1] === "/p/on/api/auto/state").length;
  const line = () => ui.text(has(has(ui.boxes["projects-panel"], "hub-row")[1], "hub-auto")[0]);
  ui.navigate("#projects");
  await ui.flush();
  const before = asked();
  await ui.elapse(2000);
  await ui.elapse(2000);
  assert.equal(asked(), before);
  assert.equal(line(), "正在读取自动流转…");
  release();
  await ui.flush();
  assert.equal(line(), "自动流转已开启 · 今日 2 次");
  await ui.elapse(2000);
  assert.equal(asked(), before + 1);
});

// ---------- 任务页 ----------

function tasks(auto, error = "", store) {
  const ui = page("#tasks", store), b = ui.boxes;
  const draw = (a, e = "", s = state) => { ui.run(`ERR.auto = ${JSON.stringify(e)}`); ui.renderState(s, a); };
  draw(auto, error);
  return { ...ui, b, draw, note: () => ui.text(b["auto-note"]), groups: () => ui.text(b["task-groups"]) };
}
const MARKED = { owner: true, starts: { "T-001": null }, assignments: { "T-001": { implementer: "claude", reviewer: "auto", can_implement: true, can_review: true } } };

test("任务页 · 已配置：不出现说明，「创建后自动开工」可用", () => {
  const ui = tasks({ ...ON, ...MARKED });
  assert.equal(ui.note(), "");
  assert.ok(!ui.b["nt-auto"].disabled && !ui.b["nt-auto-help"].hidden && ui.b["nt-auto-none"].hidden);
  assert.match(ui.groups(), /未勾选自动开工/);
  assert.match(ui.groups(), /由 Claude 自动开工/);
});

test("任务页 · 未配置：顶部一条说明，「创建后自动开工」停用并取消勾选，任务上不写自动开工和自动轮数", async () => {
  const ui = tasks({ ...OFF, ...MARKED, tasks: { "T-001": { rounds: 0, paused: "", logs: [] } } });
  assert.equal(ui.note(), "未配置自动流转：新任务不会自动开工。用「复制指令」交给对应的 Agent。怎么配置");
  assert.ok(ui.b["nt-auto"].disabled && ui.b["nt-auto-help"].hidden && !ui.b["nt-auto-none"].hidden);
  assert.match(html, /id="nt-auto-none" hidden>未配置自动流转，创建后由你复制指令开工。</);
  assert.doesNotMatch(ui.groups(), /自动开工|自动 \d|未配置/);
  assert.match(ui.groups(), /复制指令/);
  assert.match(html, /<main class="center" id="task-view"[^>]* hidden>\s*<div id="auto-note"><\/div>/);  // 在最上面，新建表单打开时也看得到
  tags(ui.b["auto-note"], "A")[0].click();
  assert.equal(ui.location.hash, "#settings");
  // 已经标记自动开工的任务仍可以取消；以前的日志和暂停原因还看得到
  ui.navigate("#tasks");
  ui.draw({ ...OFF, ...MARKED, starts: { "T-001": "claude" }, tasks: { "T-001": { rounds: 2, paused: "达到上限", logs: ["1-claude.log"] } } });
  for (const word of ["自动开工 · Claude · 未配置自动流转", "取消自动开工", "已暂停：达到上限", "1-claude.log"]) assert.ok(ui.groups().includes(word), word);
  assert.doesNotMatch(ui.groups(), /自动 \d/);
  // 在途任务的右栏也不写自动轮数
  const flight = { ...TODO, status: "doing", owner: "claude", implementers: "claude" };
  ui.draw(OFF, "", { ...state, tasks: [flight], in_flight: flight });
  assert.doesNotMatch(ui.text(ui.b.task) + ui.groups(), /自动 \d|未配置/);
});

test("任务页 · 未配置：停用时不改写记住的勾选，配置好以后还原；创建时按没有勾选发送", async () => {
  const store = storage(), key = "nexus:v5:create:", saved = () => JSON.parse(store.getItem(key)).auto_start;
  store.setItem(key, JSON.stringify({ implementer: "claude", reviewer: "codex", auto_start: true }));
  const ui = tasks(null, "", store), box = ui.b["nt-auto"];
  assert.equal(box.checked, true);  // 状态还没读到：保持原样
  ui.draw(OFF);
  assert.equal(box.checked, false);
  ui.b["nt-impl"].value = "codex";
  ui.b["nt-impl"].onchange();
  assert.equal(saved(), true);
  ui.b["nt-title"].value = "新任务";
  ui.reply({ key: "T-002", implementer: "codex", auto_start: false });
  await ui.b.newtask.onsubmit({ preventDefault() {} });
  assert.equal(ui.calls.at(-1)[1], "/api/auto/tasks");
  assert.equal(ui.calls.at(-1)[2].auto_start, false);
  assert.equal(saved(), true);
  ui.draw(OFF);  // 再刷新一次不会把停用后的状态当成原来的勾选
  ui.draw(ON);
  assert.ok(box.checked && !box.disabled && ui.b["nt-auto-none"].hidden);
});

test("任务页 · 读取失败：顶部写原因，不当成未配置，任务照常列出，单看一个任务时也有", () => {
  const ui = tasks(null, "任务库忙");
  assert.equal(ui.note(), "读不到自动流转：任务库忙");
  assert.ok(!ui.b["nt-auto"].disabled);
  assert.match(ui.groups(), /T-001/);
  ui.navigate("#tasks/T-001");
  assert.equal(ui.note(), "读不到自动流转：任务库忙");
  ui.draw(OFF);  // 上次读到的是未配置，这次读不到：停用状态保留，说明换成失败原因
  ui.draw(null, "断开");
  assert.equal(ui.note(), "读不到自动流转：断开");
  assert.ok(ui.b["nt-auto"].disabled);
});

// ---------- 只读边界和统一样式 ----------

test("页面不新增修改受保护文件或安全规则的入口：会写入的接口和以前一样，相关页面没有输入框", () => {
  const src = html.slice(html.indexOf("<script>"));
  assert.doesNotMatch(src, /\/api\/(?:security|settings|config|protected|auto\/config|auto\/init|hub\/projects\/[^`"]*(?:auto|config))[^"`]*[`"], \{/);
  const writes = new Set(Array.from(src.matchAll(/(?:autoAct|postAction|preview|checkAct)\(["`]([^"`$]+)/g), (m) => m[1]));
  assert.deepEqual([...writes].filter((p) => !["/api/auto/on", "/api/auto/off", "/api/auto/stop", "/api/auto/clean", "/api/auto/tasks/",
    "/api/auto/check", "/api/auto/check/clean",  // T-102：由人点的体检和重试清理，不改项目里的任何文件
    "/api/auto/parallel",  // T-100：由人控制的并行开关，存在数据目录里（CONFIRMED.md 2026-12-25）
    "/api/tasks/", "/api/push/preview", "/api/push"].includes(p)), []);
  for (const auto of [ON, OFF, null]) {
    const ui = settings(auto, auto ? "" : "断开"), names = ["自动流转", "GitHub 提醒", "项目", "安全"];
    for (const n of tags(ui.boxes["settings-sections"], "SECTION").filter((x) => names.some((name) => ui.text(x).startsWith(name))))
      assert.deepEqual(tags(n, "INPUT", "TEXTAREA", "SELECT"), []);
  }
});

test("两页没有遗留的旧样式：不套卡片，字重只有 400 和 600，没有字距、模糊和旧标志；弹窗和浮层同一种边框和阴影", () => {
  assert.deepEqual(html.match(/class(?:=|: )"(?:[^" ]+ )*card[ "]/g), null);
  for (const source of [html, chat]) {
    const css = styles(source);
    assert.deepEqual([...new Set(Array.from(css.matchAll(/font-weight:\s*([^;}]+)/g), (m) => m[1].trim()))].sort(), ["400", "600"]);
    assert.deepEqual(css.match(/letter-spacing|backdrop-filter/g), null);
    assert.ok(/dialog \{[^}]*border: 1px solid var\(--border\);[^}]*box-shadow: 0 12px 32px var\(--shadow\)/.test(css));
  }
  const logo = (source, re) => source.match(re)[0].match(/<path[\s\S]*<\/svg>/)[0];
  assert.equal(logo(chat, /<svg class="brand-logo"[\s\S]*?<\/svg>/), logo(html, /<svg [^>]*aria-label="RelayTern"[\s\S]*?<\/svg>/));
});

// ---------- 功能对照表 ----------

test("功能对照表 S、P、E 开头的功能都还在", () => {
  const rows = {
    S01: /const SEC_TABS = \[\["defense", "防线状态"\], \["confirmed", "已确认决策"\], \["events", "安全事件"\]\]/, S02: /"路径"\), el\("th", null, "来源"\), el\("th", null, "状态"\)/,
    S03: /"aria-label": "hook_guard"/, S04: /fixedRules\(SEC_RULES\)/, S05: /function confirmedGroups\(/, S06: /id="security-search" type="search"/,
    S07: /有未提交的修改，未提交的内容不生效[\s\S]*只显示前 200 KB/, S08: /这个文件只能由你编辑并提交，看板不提供修改入口/, S09: /"aria-label": "安全事件"/, S10: /class: "sec-task", title: "查看交接包"/,
    S11: /`读不到\$\{what\}：\$\{err\}`[\s\S]*`刷新失败：\$\{err\}`/,
    P01: /"aria-label": "项目列表"/, P02: /`tag \$\{hubClass\(p\)\}`/, P03: /settingButton\("启动"/, P04: /settingButton\("打开"/, P05: /"reason mut small"/, P06: /copyButton\("复制命令", String\(p\.attach\)\)/,
    P07: /"收起日志" : `查看日志/, P08: /项目清单来自数据目录的 projects\.json/, P09: /读不到项目列表：/,
    E01: /id="settings-nav"/, E02: /class="lock-note">标着「受保护文件」的设置只能由你改文件并提交/, E03: /"看板端口"/, E04: /"数据目录"/, E05: /picker\("theme", "颜色主题"/, E06: /picker\("accent", "强调色"/,
    E07: /picker\("fontSize", "界面字号"/, E08: /settingRow\("预览"/, E09: /settingRow\("界面语言"/, E10: /class: "auto-switch", role: "switch", onclick: clickAuto/, E11: /settingButton\("立即停止", clickStop/,
    E12: /另一个看板实例正在负责自动流转/, E13: /"所有项目每天最多调用"[\s\S]*由你手工编辑 \$\{g\.file\}/, E14: /settingRow\("本项目", /, E15: /"三家现在在做"/, E16: /"本项目每天最多调用", limit\("daily_runs"\)/,
    E17: /"每个任务最多自动轮数", limit\("max_rounds"\)/, E18: /"评审方顺序"/, E19: /"单次调用超时"/, E20: /function lockTag\(file\)[\s\S]*?"受保护文件"[\s\S]*?copyButton\("复制路径", file\)/, E21: /class: "quota-item"/,
    E22: /others \|\| \{\}/, E23: /settingButton\("标记限流"/, E24: /settingButton\("添加 API 接入"/, E25: /reservedProviders\.map\(providerPlaceholder\)/, E26: /"提醒仓库"/, E27: /"gh 状态"/, E28: /"最近检查"/, E29: /"当前打开的提醒"/,
    E30: /GitHub 提醒没发出去[\s\S]*GitHub 提醒：未配置/, E31: /settingRow\(S\.project_name, /, E32: /"允许的工作根目录"/, E33: /settingRow\("配置文件"/, E34: /settingRow\("接入新项目"/, E35: /"打开安全页"/,
    E36: /settingRow\("版本"/, E38: /需要你处理时在私有仓库开 issue，处理完自动关闭/,
  };
  assert.equal(Object.keys(rows).length, 11 + 9 + 37);  // E 开头共 38 项，E37「旧版入口」已随旧看板删除（T-125）
  for (const [id, re] of Object.entries(rows)) assert.match(html, re, id);
});

test("对照表 333 项逐项核对：331 项在其他测试或上一条里有检查，Q17 在设置页，E37「旧版入口」已删除", () => {
  const read = (file) => fs.readFileSync(path.join(__dirname, file), "utf8");
  const ids = Array.from(read("../docs/design/v6-final.md").matchAll(/^\| ([A-WYZ]\d\d) \|/gm), (m) => m[1]);  // X01–X04 是新加的展示，不计入
  assert.equal(new Set(ids).size, 333);
  assert.match(html, /name: "limited_until"[\s\S]*settingButton\("标记限流"/);  // Q17
  const others = fs.readdirSync(__dirname).filter((f) => /^test_v5_\w+\.js$/.test(f) && f !== path.basename(__filename));
  const named = new Set(others.map((f) => read(f)).join("\n").match(/\b[A-Z]\d\d\b/g));
  assert.deepEqual(ids.filter((id) => !named.has(id) && !/^[SPE]/.test(id)), ["Q17"]);
});
