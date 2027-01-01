// node --test tests/test_v5_finish.js
// T-083 界面收尾：产品名和版本、额度方块随字号放大、预览主按钮、切回工作台时群聊停在最新消息、接力线不写「已核对」、Git 概览的警告和「至少 N 个」。
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const vm = require("node:vm");
const { html, chat, chatTr, page, storage, styles, palettes, luminance } = require("./v5_dom");

const css = styles(html).replace(/\/\*[\s\S]*?\*\//g, "");
const tick = () => new Promise((resolve) => setImmediate(resolve));
function find(node, pick) {
  if (typeof node === "string") return [];
  return [...(pick(node) ? [node] : []), ...Array.from(node.children).flatMap((n) => find(n, pick))];
}
const has = (node, name) => find(node, (n) => String(n.className || "").split(" ").includes(name));

// ---------- 产品名和版本（T-148） ----------

test("标题和左上角写产品名，设置里的版本写 0.1 测试版，页面上不再有 V5；网址 /v5 和存储键名不变", () => {
  assert.match(html, /<title>RelayTern 接力燕鸥<\/title>/);
  assert.match(html, /<div class="brand-name">RelayTern <span>接力燕鸥<\/span><\/div>/);
  const ui = page("#settings");
  assert.match(ui.text(ui.boxes["settings-sections"]), /版本0\.1 测试版 · 本地运行/);
  assert.doesNotMatch(html, /V5/);
  assert.doesNotMatch(chat.replace(/\/\*[\s\S]*?\*\/|<!--[\s\S]*?-->|\/\/[^\n]*/g, ""), /V5/);  // 群聊页只有注释里提到
  assert.match(html, /"nexus:v5:"/);
  assert.match(html, /`nexus:v5:\$\{foldProject\}/);
});

// ---------- 额度方块 ----------

test("顶栏 CL、CX、AG 方块和字母一起随字号放大，各档字号下字母两边都留得出空", () => {
  const rule = css.match(/\.q-av \{([^}]*)\}/)[1];
  const px = (name) => Number(rule.match(new RegExp(`(?:^|[\\s;])${name}: calc\\((\\d+)px \\* var\\(--fs-scale\\)\\)`))[1]);
  const [width, height, font] = ["width", "height", "font-size"].map(px);
  assert.deepEqual([width, height, font], [20, 20, 12]);
  for (const size of [12, 14, 16, 18]) {
    const scale = size / 14, letters = 2 * .68 * font * scale;  // 半粗大写字母的宽度按 0.68em 估
    assert.ok((width * scale - letters) / 2 >= 1.5, String(size));
  }
});

// ---------- 预览主按钮 ----------

test("预览的主按钮和真的主按钮用同一条样式，五种主题乘六种强调色（加跟随主题）文字对比度都不低于 4.5:1", () => {
  const ui = page("#settings", storage()), box = ui.boxes["settings-sections"], colors = palettes(html);
  const preview = has(box, "appearance-preview")[0].children.find((n) => typeof n !== "string");
  assert.equal(ui.text(preview), "主按钮");
  assert.equal(preview.className, "btn primary");
  assert.match(css, /\.btn\.primary \{ background: var\(--accent\); color: var\(--on-accent\);/);
  // 不能落进「停用」样式：那是虚线边框、灰字、没有底色
  assert.ok(!preview.disabled && preview["aria-disabled"] == null);
  assert.equal(preview.style?.background, undefined);

  const options = ui.buttons(box), choose = (value) => options.find((b) => b.value === value).click();
  const accents = ["#38A3B5", "#6B8CE6", "#9B7BD6", "#35A07E", "#D9A24A", "#8C95A3"], seen = new Set();
  for (const theme of ["light", "dark", "midnight", "cyber", "contrast"]) {
    choose(theme);
    for (const accent of ["theme", ...accents]) {
      choose(accent);
      const value = (key) => ui.root.style["--" + key] || colors[ui.root.dataset.theme][key];
      const [a, b] = [luminance(value("accent")), luminance(value("on-accent"))];
      assert.ok((Math.max(a, b) + .05) / (Math.min(a, b) + .05) >= 4.5, `${theme} ${accent}`);
      if (accent !== "theme") assert.equal(value("accent"), accent);
      seen.add(value("accent"));
    }
  }
  assert.equal(seen.size, 7);
});

test("预览的主按钮点击没有动作，键盘停不到，读屏念「主按钮示例」", () => {
  const ui = page("#settings", storage()), preview = has(ui.boxes["settings-sections"], "appearance-preview")[0].children.find((n) => typeof n !== "string");
  assert.equal(preview.tagName, "SPAN");  // 不是 button，也没有 tabindex
  assert.deepEqual([preview.role, preview["aria-label"], preview.tabindex, preview.onclick], ["img", "主按钮示例", undefined, undefined]);
  assert.match(css, /\.appearance-preview \.btn \{ pointer-events: none; \}/);
  assert.deepEqual(ui.calls, []);
});

// ---------- 群聊停在最新消息 ----------

const chatScript = chat.slice(chat.indexOf("<script>") + 8, chat.lastIndexOf("</script>"));
const between = (from, to) => {
  const start = chatScript.indexOf(from), end = chatScript.indexOf(to, start);
  assert.ok(start >= 0 && end > start, from);
  return chatScript.slice(start, end);
};
// 直接运行 chat.html 里的刷新和滚动代码；只模拟排版：看不见时高度是 0、设置滚动位置无效，和浏览器里 display:none 的规则一样。
// observer：iframe 藏起来再显示时 ResizeObserver 会不会触发；keep：藏起来以后浏览器记不记得滚动位置。两种都要能用。
function chatLog({ visible = true, observer = true, keep = true, old = false } = {}) {
  const VIEW = 600, LONG = 400, FOLDED = 120, rows = [];
  let top = 0, shown = visible, timers = [], resized, source = { messages: [], running: [], queue: [], streak: 0, max: 3 };
  const listeners = {}, parent = {}, total = () => rows.reduce((sum, r) => sum + r.height, 0);
  const log = {
    get clientHeight() { return shown ? VIEW : 0; }, get clientWidth() { return shown ? 800 : 0; }, get scrollHeight() { return shown ? Math.max(VIEW, total()) : 0; },
    get scrollTop() { return shown ? Math.min(top, Math.max(0, total() - VIEW)) : 0; },
    set scrollTop(v) { if (!shown) return; top = Math.max(0, Math.min(v, total() - VIEW)); log.onscroll?.(); },
    addEventListener(type, fn) { this["on" + type] = fn; }, get children() { return rows; },
  };
  const other = { textContent: "", classList: { toggle() {} } }, noop = () => {};
  const context = vm.createContext({
    $: (id) => id === "log" ? log : other, members: {}, location: { origin: "o" }, all: [], lastId: 0, S: null, loading: false, pending: false,
    api: async () => source, setupFrame: noop, renderTypers: () => false, renderStreak: noop, renderGroups: noop, renderMe: noop, renderInfo: noop, renderUsage: noop,
    showError(e) { throw Error(e); },
    addMessage(m) { const row = { id: m.id, height: LONG }; rows.push(row); return row; },
    fitFolds(list) { if (shown) for (const row of list) row.height = FOLDED; },  // 看不见时量不了，长消息先按全文高度放着
    setTimeout(fn) { timers = [fn]; return 1; }, clearTimeout() { timers = []; },
    ResizeObserver: class { constructor(fn) { resized = fn; } observe() {} },
    window: { parent, addEventListener(type, fn) { listeners[type] = fn; } },
  });
  vm.runInContext(chatTr + between("let pinned = true", "// ---------- 贴图") + between("let fitTimer = 0", "\nrefresh();"), context);
  if (old) vm.runInContext(`nearBottom = () => { const log = $("log"); return log.scrollHeight - log.scrollTop - log.clientHeight < 80; }; comeBack = () => {};`, context);  // T-083 之前的算法
  const settle = () => { const due = timers; timers = []; due.forEach((fn) => fn()); };
  const frame = () => { if (observer) resized(); };
  const tell = (on, from = {}) => listeners.message({ origin: "o", source: parent, data: { type: "nexus-theme", visible: on }, ...from });
  let id = 0;
  return {
    log, tell, settle, timers: () => timers.length,
    gap: () => log.scrollHeight - log.scrollTop - log.clientHeight,
    async receive(n) { source = { ...source, messages: Array.from({ length: n }, () => ({ id: ++id })) }; await vm.runInContext("refresh()", context); },
    hide() { shown = false; if (!keep) top = 0; frame(); if (!old) tell(false); settle(); },
    show() { shown = true; frame(); if (!old) tell(true); settle(); },
    draw() { frame(); settle(); },
  };
}

test("复现：按以前的算法，先开设置页再切到工作台，群聊停在最上面；切走期间来了新消息，切回来也不在最新一条", async () => {
  const first = chatLog({ visible: false, old: true });
  await first.receive(30);
  first.show();
  assert.equal(first.log.scrollTop, 0);
  assert.ok(first.gap() > 1000);
  const away = chatLog({ old: true });
  await away.receive(30);
  away.draw();
  assert.equal(away.gap(), 0);
  away.hide();
  await away.receive(3);
  away.show();
  assert.ok(away.gap() >= 80);
});

const BROWSERS = [true, false].flatMap((observer) => [true, false].map((keep) => ({ observer, keep })));

test("先打开别的页面再切到工作台：群聊停在最新消息，长消息折叠后也还在底部", async () => {
  for (const how of BROWSERS) {
    const ui = chatLog({ visible: false, ...how });
    ui.tell(false);  // 群聊加载完成时外层发来的第一条
    await ui.receive(30);
    ui.settle();
    ui.show();
    assert.ok(ui.log.scrollTop > 0);
    assert.equal(ui.gap(), 0, JSON.stringify(how));
    await ui.receive(2);
    assert.equal(ui.gap(), 0);
  }
});

test("停在底部时切走，期间来了新消息，切回来停在最新一条；切换多次都一样", async () => {
  for (const how of BROWSERS) {
    const ui = chatLog(how);
    await ui.receive(30);
    ui.draw();
    if (!how.observer) ui.tell(true);
    assert.equal(ui.gap(), 0);
    for (let i = 0; i < 3; i++) {
      ui.hide();
      await ui.receive(i);  // 第一次没有新消息
      ui.show();
      assert.equal(ui.gap(), 0, JSON.stringify([how, i]));
    }
  }
});

test("正往上翻着看历史时切走再切回，不会被拉到底部；看得见时来新消息也不动", async () => {
  const ui = chatLog();
  await ui.receive(30);
  ui.draw();
  ui.log.scrollTop = 500;
  await ui.receive(1);
  assert.equal(ui.log.scrollTop, 500);
  ui.hide();
  await ui.receive(3);
  ui.show();
  assert.equal(ui.log.scrollTop, 500);
  ui.log.scrollTop = ui.log.scrollHeight;  // 翻回底部后重新跟着最新消息
  ui.hide();
  await ui.receive(3);
  ui.show();
  assert.equal(ui.gap(), 0);
  for (const from of [{ origin: "x" }, { source: {} }]) {  // 其他来源的消息不理
    ui.tell(true, from);
    assert.equal(ui.timers(), 0);
  }
});

test("工作台切走和切回时告诉群聊看不看得见；群聊还没打开、或在其他页面之间切换时不发", async () => {
  const ui = page("#settings"), frame = ui.boxes.chat, sent = [];
  frame.contentWindow = { postMessage(data, origin) { assert.equal(origin, ui.location.origin); sent.push([data.type, data.visible]); } };
  ui.navigate("#");
  ui.navigate("#settings");
  assert.deepEqual(sent, []);
  ui.reply({ group: "main", groups: [], members: [] });
  await ui.loadChat("main");
  frame.onload();  // 在设置页里加载完成
  ui.reply({}, 400);
  ui.reply({}, 400);
  ui.navigate("#git");
  await tick();
  assert.deepEqual(sent, [["nexus-theme", false]]);
  ui.navigate("#");
  ui.navigate("#tasks");
  ui.navigate("#");
  assert.deepEqual(sent.slice(1), [["nexus-theme", true], ["nexus-theme", false], ["nexus-theme", true]]);
});

// ---------- 竖向接力线 ----------

test("任务详情里「完成」一步不写「已核对」；未核对的完成照常写原因", () => {
  const rows = (action, detail) => {
    const ui = page(), at = (i) => new Date(Date.parse("2026-01-01T09:00:00Z") + i * 600e3).toISOString();
    const events = [["human", "create", null, "todo"], ["claude", "claim", "todo", "doing"], ["claude", "submit", "doing", "review"], ["codex", "claim", "review", "reviewing"],
      ["codex", "review_pass", "reviewing", "approve"], ["human", action, "approve", "done", detail]]
      .map(([actor, action, from_status, to_status, detail = ""], i) => ({ id: i, actor, action, from_status, to_status, detail, created_at: at(i) }));
    ui.run(`renderDetail(${JSON.stringify({ task: { id: 7, key: "T-007", title: "测试", status: "done", implementers: "claude" }, events, notes: [] })})`);
    return ui.text(find(ui.boxes["d-events"], (n) => n.tagName === "LI").at(-1));
  };
  const done = rows("done", "已核对");
  assert.match(done, /^你提交并完成.*待人工确认 → 已完成 · done$/);
  assert.doesNotMatch(done, /已核对/);
  assert.match(rows("done_unverified", "a.py：内容不同"), /^你提交并完成（未核对）.*a\.py：内容不同/);
});

// ---------- Git 概览 ----------

const status = { branch: "main", remote: "origin", upstream: "main", ahead: 0, behind: 0, problem: null };
const overview = { ...status, remote_url: "u", auth: "https", dirty: 0, user_name: "a", user_email: "b", head: null, problems: [] };
async function git(push, flags, more = {}, limit = 20) {  // flags 从新到旧：1 已推送，0 未推送
  const ui = page();
  ui.show("approve", null, push);
  ui.reply({ ...overview, ...push, ...more });
  ui.reply({ limit, problem: null, commits: flags.map((p, i) => ({ hash: "c" + i, subject: "提交" + i, author: "a", time: new Date().toISOString(), pushed: !!p })) });
  ui.navigate("#git");
  await tick();
  const panel = ui.boxes["git-panel"];
  return { ...ui, panel, bar: () => ui.text(ui.boxes["git-push-text"]), notes: () => ui.text(has(panel, "git-notes")[0]), lines: () => has(panel, "gline").map(ui.text) };
}

test("推送状态有警告时一定显示出来：没有待推送的提交时也写，且只写一遍", async () => {
  const warn = "远程地址读取失败，请在命令行检查", other = "没有配置远程仓库";
  const count = (ui, text) => (ui.bar() + ui.notes()).split(text).length - 1;
  for (const ahead of [0, 2]) {
    const ui = await git({ ...status, ahead, problem: ahead ? warn : `没有要推送的提交；${warn}` }, ahead ? [0, 0, 1] : [1, 1], { problems: [warn, other] });
    assert.equal(count(ui, warn), 1, String(ahead));
    assert.equal(count(ui, other), 1, String(ahead));  // 推送条里没有的写在上面
    assert.doesNotMatch(ui.bar(), /没有要推送的提交/);
  }
  const clean = await git({ ...status, problem: "没有要推送的提交" }, [1, 1]);
  assert.equal(clean.bar(), "没有待推送的提交main 和 origin/main 一致（按本地记录）");
  assert.equal(clean.notes(), "");
  // 读不到推送状态：推送条写的是读取失败，概览里的警告不能当成写过了
  const lost = await git(null, [1, 1], { problems: [warn] });
  lost.run('ERR.push = "看板忙"; render()');
  assert.equal(lost.bar(), "读不到推送状态看板忙");
  assert.match(lost.notes(), new RegExp(warn));
});

test("读不到推送状态、待推送的又超过读取上限时写「至少 N 个」；数得清时照常写准确的数", async () => {
  const lines = async (push, flags, more) => (await git(push, flags, more)).lines();
  assert.deepEqual(await lines(null, Array(20).fill(0), { ahead: 60 }), ["待推送至少 20 个，这里列出最近的 12 个"]);
  assert.deepEqual(await lines(null, Array(20).fill(0), { ahead: 20 }), ["待推送 20 个，这里列出最近的 12 个"]);  // 概览里的数正好对得上
  assert.deepEqual(await lines(null, Array(19).fill(0), { ahead: 19 }), ["待推送 19 个，这里列出最近的 12 个"]);  // 历史全读到了
  assert.deepEqual(await lines(null, [0, 0, 1], { ahead: 2 }), ["待推送 2 个", "以下已在 origin/main"]);
  assert.deepEqual(await lines({ ...status, ahead: 60 }, Array(20).fill(0)), ["待推送 60 个，这里列出最近的 12 个"]);  // 推送状态读得到：用它的数
});
