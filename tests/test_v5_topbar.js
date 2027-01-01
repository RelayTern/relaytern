// node --test tests/test_v5_topbar.js
// V6 顶栏（T-075，docs/design/v6-final.md）：自动流转开关、今日次数（停下时换成原因）和「立即停止」直接放在顶栏，
// 三家额度每家只写剩得少的一项；未配置自动流转用中性灰、开关和立即停止停用，也不列进「待你处理」。
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { html, page, styles } = require("./v5_dom");

const flush = () => new Promise((resolve) => setImmediate(resolve));
function find(node, pick) {
  if (typeof node === "string") return [];
  return [...(pick(node) ? [node] : []), ...Array.from(node.children).flatMap((n) => find(n, pick))];
}
const state = { project_name: "cgm", tasks: [], agents: [{ name: "claude" }, { name: "codex" }, { name: "agy" }] };
const base = { enabled: false, owner: true, runs: 2, daily_runs: 12, max_rounds: 3, tasks: {} };
const at = Date.now() / 1000, reset = "2030-02-09T12:30:00Z";
const win = (short, week) => ({ "5h": { remaining: short, reset }, weekly: { remaining: week, reset } });
const css = styles(html);

function top(auto, hash = "") {
  const ui = page(hash);
  ui.renderState(state, auto);
  return ui;
}
const quota = (ui) => Array.from(ui.boxes["quota-bar"].children).map(ui.text);

test("开关直接在顶栏：关着时点一下开启，开着时点一下关闭；失败时在菜单里写原因", async () => {
  const ui = top(base), b = ui.boxes, sw = b["auto-switch"];
  assert.equal(b["auto-bar"].hidden, false);
  assert.match(html, /<button type="button" class="auto-switch" id="auto-switch" role="switch" aria-checked="false" aria-label="自动流转"><\/button>/);
  assert.deepEqual([sw["aria-checked"], sw["aria-disabled"], sw.title], ["false", "false", "点一下开启"]);
  assert.equal(ui.text(b["auto-state"]), "自动流转 关");
  ui.reply();
  sw.click();
  await flush();
  assert.deepEqual(ui.calls, [["POST", "/api/auto/on", {}]]);
  assert.equal(b.toast.textContent, "已开启自动流转");
  ui.renderState(state, { ...base, enabled: true });
  assert.equal(sw["aria-checked"], "true");
  assert.equal(sw.title, "点一下关闭：正在运行的调用会跑完");
  assert.equal(ui.text(b["auto-state"]), "自动流转 开");
  ui.reply({ error: "受保护路径有改动" }, 409);
  sw.click();
  await flush();
  assert.deepEqual(ui.calls.at(-1), ["POST", "/api/auto/off", {}]);
  assert.match(ui.text(b["auto-panel"]), /自动流转：受保护路径有改动/);
  assert.match(css, /\.auto-switch\[aria-checked="true"\] \{ background: var\(--accent\);/);
});

test("立即停止在顶栏，描边红字、和开关隔开；点了先确认（默认焦点在取消），取消不发请求", async () => {
  const ui = top({ ...base, enabled: true }), b = ui.boxes;
  assert.match(html, /<button type="button" class="btn danger auto-stop" id="auto-stop">立即停止<\/button>/);
  assert.match(css, /\.btn\.danger \{ color: var\(--danger\); background: transparent; border-color: var\(--danger-border\); \}/);
  assert.match(css, /\.auto-stop \{[^}]*margin-left: 4px;/);
  let focused = "";
  b["stop-cancel"].focus = () => { focused = "取消"; };
  b["auto-stop"].click();
  assert.ok(b["stop-dialog"].open);
  assert.equal(focused, "取消");
  b["stop-cancel"].click();
  assert.equal(b["stop-dialog"].open, false);
  assert.deepEqual(ui.calls, []);
  b["auto-stop"].click();
  ui.reply();
  await b["stop-ok"].click();
  await flush();
  assert.deepEqual(ui.calls, [["POST", "/api/auto/stop", {}]]);
  assert.equal(b.toast.textContent, "已立即停止");
});

test("停下后原因替换今日次数：放不下时截断，悬停和点开都能看全文；恢复后又写今日次数", () => {
  const why = "受保护路径有改动：.nexus/auto.toml、AGENTS.md（需要你确认后再手动开启）";
  const global = { runs: 7, limit: 30, project_runs: 2, agents: {} };
  const ui = top({ ...base, halt: why, global }), b = ui.boxes, pill = b["pill-auto"];
  assert.equal(pill.className, "paused");
  assert.equal(ui.text(pill), why);
  assert.equal(pill.children[0].className, "why");
  assert.ok(pill.title.startsWith(why + " · 所有项目合计"));
  const panel = ui.text(b["auto-panel"]);
  assert.ok(panel.includes("所有项目合计今日 7 / 30 次") && panel.includes(why), panel);
  // 截断：1600px 以下最多 80px、以上 280px，顶栏在 1200px 以上不换行，原因所在的那组可以缩短
  assert.match(css, /#pill-auto \.why \{ min-width: 0; max-width: 80px; overflow: hidden; text-overflow: ellipsis; \}/);
  assert.match(css, /@media \(min-width: 1600px\) \{(?:\s*[^{}@]+\{[^}]*\})*?\s*#pill-auto \.why \{ max-width: 280px; \}/);
  assert.match(css, /@media \(min-width: 1200px\) \{\s*header\.top \{ flex-wrap: nowrap; \}\s*header\.top > \* \{ flex-shrink: 0; \}\s*header\.top > \.spacer, header\.top > \.auto \{ flex-shrink: 1; min-width: 0; \}/);
  ui.renderState(state, { ...base, global });
  assert.equal(pill.className, "");
  assert.equal(ui.text(pill), "今日 7 / 30 次");
  assert.match(ui.text(b["auto-panel"]), /没有停下。停下时这里写原因。/);
});

test("顶栏额度每家只写 5 小时和每周里剩得少的一项并写明是哪个，低于 20% 标黄、用完标红；悬停和键盘聚焦看两项", () => {
  const ui = top({ ...base, usage: { claude: { at, windows: win(10, 60) }, codex: { at, windows: win(42, 18.5) }, agy: { at, windows: win(0, 3) } } });
  const bar = ui.boxes["quota-bar"];
  assert.deepEqual(quota(ui), ["CL5 小时10%", "CX每周18%", "AG5 小时0%"]);
  assert.deepEqual(find(bar, (n) => n.tagName === "B").map((n) => n.className), ["warn", "warn", "fail"]);
  assert.deepEqual(Array.from(bar.children).map((q) => [q.children[0].style.background, q.children[0].style.color]),
    ["claude", "codex", "agy"].map((a) => [`var(--${a}-bg)`, `var(--${a}-fg)`]));  // 标识方块用三家标识色
  const time = ui.run(`fmtShortTime("${reset}")`), tip = ui.text(ui.boxes["quota-tip"]);
  assert.ok(tip.startsWith(`5 小时每周Claude10% ${time} 重置60% ${time} 重置Codex42% ${time} 重置18% ${time} 重置Antigravity0% ${time} 重置3% ${time} 重置`), tip);
  assert.ok(tip.endsWith("顶栏只写剩得较少的一项。点一下看明细"));
  assert.match(html, /<button type="button" class="qbar" id="quota-bar" aria-label="三家剩余额度，点开看明细" aria-describedby="quota-tip"><\/button>\s*<div class="qtip" id="quota-tip" role="tooltip"><\/div>/);
  assert.match(css, /\.quota:hover \.qtip, \.qbar:focus-visible \+ \.qtip \{ display: block; \}/);
  ui.renderState(state, { ...base, usage: { codex: { at, windows: win(20, 20) } } });
  assert.equal(quota(ui)[1], "CX5 小时20%");  // 正好 20% 不标黄
  assert.equal(find(bar, (n) => n.tagName === "B")[0].className, "");
});

test("点额度进入设置的「模型与供应商」；额度在顶栏里，每个页面都看得到", () => {
  const header = html.match(/<header class="top">([\s\S]*?)<\/header>/)[1];
  assert.match(header, /<div class="quota" id="quota" hidden>/);
  for (const hash of ["", "#tasks", "#tasks/flight", "#settings"]) assert.equal(top({ ...base, usage: {} }, hash).boxes.quota.hidden, false, hash);
  const ui = top(base), b = ui.boxes;
  assert.equal(page().boxes.quota.hidden, true);  // 还没读到 /api/auto/state 时先不显示
  const cards = find(b["settings-sections"], (n) => n.tagName === "SECTION");
  let scrolled = null;
  cards.forEach((card) => { card.scrollIntoView = () => { scrolled = card; }; });
  b["quota-bar"].click();
  assert.equal(ui.location.hash, "#settings");
  ui.navigate("#settings");
  assert.ok(ui.text(scrolled).startsWith("模型与供应商"));
  assert.deepEqual(ui.buttons(b["settings-nav"]).filter((x) => x["aria-current"] === "location").map(ui.text), ["模型与供应商"]);
  scrolled = null;
  b["quota-bar"].click();  // 已在设置页：直接滚过去
  assert.ok(ui.text(scrolled).startsWith("模型与供应商"));
  assert.deepEqual(ui.calls, []);
});

test("查询失败：有上次的数字照常写较少的一项、头像加虚线框，悬停写原因和数字的时间；从没成功写查询失败；整个读不到也有样子", () => {
  const ui = top({ ...base, usage: {
    codex: { at, error: "查询超时", windows: win(42, 60) },
    claude: { error: "Claude 命令失败，未收到额度事件" },
    agy: { at, stale: true, windows: win(70, 80) },
  } });
  const [claude, codex, agy] = ui.boxes["quota-bar"].children;
  assert.equal(ui.text(claude), "CL查询失败");
  assert.equal(claude.children[1].className, "warn");
  assert.equal(ui.text(codex), "CX5 小时42%");
  assert.deepEqual([claude, codex, agy].map((q) => q.children[0].className), ["q-av q-old", "q-av q-old", "q-av q-old"]);
  assert.match(css, /\.q-av\.q-old \{ outline: 1px dashed var\(--warning\);/);
  const tip = ui.text(ui.boxes["quota-tip"]), when = ui.run(`fmtShortTime(${at * 1000})`);
  assert.ok(tip.includes("本次查询失败：Claude 命令失败，未收到额度事件"), tip);
  assert.ok(tip.includes(`本次查询失败：查询超时。显示 ${when} 的数字`), tip);
  assert.ok(tip.includes(`数字可能过期（${when} 的数据）`), tip);
  ui.run('ERR.auto = "连接已断开"');
  ui.renderState(state, null);
  assert.equal(ui.boxes.quota.hidden, false);
  assert.deepEqual(quota(ui), ["CL查询失败", "CX查询失败", "AG查询失败"]);
  assert.match(ui.text(ui.boxes["quota-tip"]), /读不到额度：连接已断开/);
});

test("已重置：一项已重置时写另一项，两项都已重置写「已重置」；没有数据写「额度未知」；悬停写「已重置，等待更新」", () => {
  const ui = top({ ...base, usage: {
    claude: { at, windows: { "5h": { remaining: 5, reset }, weekly: { reset, expired: true } } },
    codex: { at, windows: { "5h": { reset, expired: true }, weekly: { reset, expired: true } } },
    agy: { at, windows: { "5h": { reset, expired: true }, weekly: { remaining: 70, reset } } },
  } });
  assert.deepEqual(quota(ui), ["CL5 小时5%", "CX已重置", "AG每周70%"]);
  const tip = ui.text(ui.boxes["quota-tip"]);
  assert.match(tip, /Codex已重置，等待更新已重置，等待更新Antigravity已重置，等待更新70%/);
  ui.renderState(state, { ...base, usage: { codex: { at, windows: { "5h": { error: "usedPercent 缺失或无效" }, weekly: {} } } } });
  assert.deepEqual(quota(ui), ["CL额度未知", "CX额度未知", "AG额度未知"]);
  assert.match(ui.text(ui.boxes["quota-tip"]), /Codex未知未知/);
});

test("未配置自动流转：开关和立即停止停用并写「未配置」，用中性灰；点开有说明和「怎么配置」", () => {
  for (const auto of [{ ...base, halt: "未配置自动流转" }, { ...base, halt: "", start_error: "未配置自动流转" }]) {
    const ui = top(auto), b = ui.boxes, sw = b["auto-switch"], stop = b["auto-stop"];
    assert.deepEqual([sw["aria-disabled"], sw["aria-checked"], sw["aria-label"]], ["true", "false", "自动流转，未配置"]);
    assert.match(sw.title, /未配置自动流转/);
    assert.equal(ui.text(b["auto-state"]), "自动流转");
    assert.equal(ui.text(b["pill-auto"]), "未配置");
    assert.equal(b["pill-auto"].className, "idle");
    assert.equal(stop["aria-disabled"], "true");
    assert.equal(stop.title, "没有配置自动流转，没有可停的调用");
    sw.click();
    stop.click();
    assert.ok(!b["stop-dialog"].open);
    assert.deepEqual(ui.calls, []);
    const panel = ui.text(b["auto-panel"]);
    assert.match(panel, /^这个项目还没有配置自动流转没有找到 \.nexus\/auto\.toml。不会调起任何 CLI，任务由你复制指令手动开工。怎么配置.*本项目今日 2 次$/);
    assert.doesNotMatch(panel, /停下|上限 12/);
    const how = find(b["auto-panel"], (n) => n.tagName === "A")[0];
    assert.equal(ui.text(how), "怎么配置");
    how.click();
    assert.equal(ui.location.hash, "#settings");
  }
  // 中性灰：虚线边框、灰字，不用警告色和失败色
  assert.match(css, /#pill-auto\.idle \{ color: var\(--muted\); \}/);
  assert.match(css, /\.auto-switch\[aria-disabled="true"\] \{ border-style: dashed;/);
  assert.match(css, /\.btn\.danger:hover:enabled:not\(\[aria-disabled="true"\]\) \{/);  // 停用的立即停止悬停不变红
  assert.match(css, /\.btn:disabled, \.btn\[aria-disabled="true"\] \{[^}]*color: var\(--muted\); background: transparent; border: 1px dashed var\(--border-strong\);/);
});

test("未配置自动流转不列进「待你处理」，其他停下原因仍会出现（本项目和其他项目都一样）", () => {
  const ui = page(), box = ui.boxes.attention;
  for (const auto of [{ ...base, halt: "未配置自动流转" }, { ...base, start_error: "未配置自动流转" }]) {
    ui.show(null, auto);
    assert.equal(ui.text(box), "待你处理没有等你处理的事");
  }
  ui.show(null, { ...base, halt: "超过每日上限" });
  assert.match(ui.text(box), /^1待你处理cgm · 自动流转停下 · 超过每日上限查看设置$/);
  ui.show(null, base);
  ui.run(`remoteProjects = new Map([["demo", [{ tasks: [] }, { tasks: {}, halt: "未配置自动流转" }, ""]],
    ["shop", [{ tasks: [] }, { tasks: {}, halt: "保护路径变动" }, ""]]]); renderAttention()`);
  assert.match(ui.text(box), /^1待你处理shop · 自动流转停下 · 保护路径变动查看设置$/);
});

test("功能对照表 G01–G33（顶栏与全局）都还在", () => {
  const header = html.match(/<header class="top">([\s\S]*?)<\/header>/)[1];
  const inHeader = {
    G01: /<svg [^>]*aria-label="RelayTern"/, G02: /多模型协同开发平台/, G03: /<details class="proj-switch" id="proj-switch"/,
    G04: /id="tab-workbench"[^>]*>[\s\S]*?工作台<\/a>/, G05: /id="tab-tasks">[\s\S]*?任务<\/a>/, G06: /id="tab-git">[\s\S]*?Git<\/a>/,
    G07: /id="tab-security"[^>]*>[\s\S]*?安全<\/a>/, G08: /id="tab-projects">[\s\S]*?项目<\/a>/, G09: /id="tab-settings" aria-label="设置"/,
    G10: /id="pill-conn" class="pill" role="status"/, G11: /id="auto-switch"/, G13: /id="auto-stop"/, G14: /id="pill-auto"/, G16: /id="auto-panel"/,
  };
  for (const [id, re] of Object.entries(inHeader)) assert.match(header, re, id);
  const ui = top({ ...base, global: { runs: 7, limit: 30, project_runs: 2, agents: {} } }), b = ui.boxes;
  // G10 连接状态（在线、断开重连）
  ui.run("setConn(true)");
  assert.equal(ui.text(b["pill-conn"]), "● 看板在线");
  ui.run("setConn(false)");
  assert.equal(ui.text(b["pill-conn"]), "✕ 连接断开，正在重连");
  assert.equal(b["pill-conn"].className, "pill err");
  // G14 今日次数 / 上限，G15 本项目今日次数（悬停提示和菜单）
  assert.equal(ui.text(b["pill-auto"]), "今日 7 / 30 次");
  assert.match(b["pill-auto"].title, /本项目今日 2 次/);
  assert.match(ui.text(b["auto-panel"]), /本项目今日 2 次，上限 12 次/);
  // G18 按 Esc 或点外面收起菜单（点外面、点群聊区见 test_v5_details.js）
  b["auto-menu"].open = true;
  ui.run('window.onkeydown({ key: "Escape" })');
  assert.equal(b["auto-menu"].open, false);
  // G12 关闭 / G13 立即停止 / G16 停下原因 / G17 报错 / G19 确认弹窗 / G33 未配置：见上面的用例
  assert.match(html, /<dialog id="stop-dialog"[\s\S]*?id="stop-cancel"[\s\S]*?id="stop-ok"/);  // G19
  for (const id of ["left-handle", "right-handle", "toast", "online-box", "task"]) assert.ok(b[id], id);  // G20 G21 G23 G29 G28
  assert.match(html, /localStorage\.setItem\("nexus:v5:" \+ key/);  // G22
  assert.match(html, /class="err" role="alert"/);  // G24
  assert.match(html, /new EventSource\(local\("\/api\/stream"\)\)[\s\S]*setTimeout\(connect, 5000\)/);  // G25
  assert.match(html, /setInterval\(updateClock, 1000\)/);  // G26
  assert.match(html, /function baseOf\(path\)/);  // G27
  // G30 独立评审：见 test_v5_restored.js
  assert.match(html, /system: "跟随系统"/);  // G31
  assert.match(css, /@media \(prefers-reduced-motion: reduce\)/);  // G32
  // G32 顶栏开关在 .app 外面：滑块的过渡只在 no-preference 下启用，reduce 下显式取消
  const reduced = css.match(/@media \(prefers-reduced-motion: reduce\) \{([^@]*?)\n  \}/)[1];
  assert.match(reduced, /\.auto-switch::after \{ transition: none !important; \}/);
  assert.match(css, /@media \(prefers-reduced-motion: no-preference\) \{ \.auto-switch::after \{ transition: left \.15s; \} \}/);
  const outside = css.replace(/@media \(prefers-reduced-motion: no-preference\) \{ [^\n]*\}/g, "");
  assert.doesNotMatch(outside, /\.auto-switch[^{}]*\{[^}]*transition: (?!none)/);
});
