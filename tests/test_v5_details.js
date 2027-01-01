// node --test tests/test_v5_details.js
// T-086 界面细节：两个顶栏菜单的收起、点遮罩关闭详情、强调色悬停、滚动条、群聊页顶栏名称、设置页左栏、摘要条的头像。
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { html, page, chat, origin, system, chatPage, styles, mediaBlocks, palettes, luminance } = require("./v5_dom");

const MENUS = [["proj-switch", "proj-current"], ["auto-menu", "pill-auto"]];
const colors = palettes(html), contrast = (a, b) => (Math.max(luminance(a), luminance(b)) + .05) / (Math.min(luminance(a), luminance(b)) + .05);

function store(entries = {}) {
  const data = new Map(Object.entries(entries));
  return { data, getItem: (key) => data.get(key) ?? null, setItem: (key, value) => data.set(key, value) };
}

// ---------- 顶栏菜单 ----------

function menus() {  // 假 DOM 没有 contains 和焦点：按菜单自己的子树算 contains，focus 记下最后一次
  const ui = page(), b = ui.boxes, state = { focused: "" };
  const inside = (root, node) => root === node || Array.from(root.children || []).some((n) => inside(n, node));
  for (const [menu, button] of MENUS) {
    const kids = [b[button], b[menu === "auto-menu" ? "auto-panel" : "proj-menu"]];
    b[menu].contains = (node) => node === b[menu] || kids.some((k) => inside(k, node));
    b[button].focus = () => { state.focused = button; };
  }
  const click = (target) => ui.run("window").onclick({ target });
  // 浏览器里点菜单按钮：先冒泡到 window 的 click，再由 <details> 自己切换
  const toggle = (menu, button) => { click(b[button]); b[menu].open = !b[menu].open; };
  return { ...ui, b, state, clickAt: click, toggle, opened: () => MENUS.map(([menu]) => menu).filter((menu) => b[menu].open) };
}

for (const [menu, button] of MENUS) {
  test(`${menu}：点外面收起，点菜单里面不收起，不动焦点`, () => {
    const ui = menus(), { b } = ui;
    ui.toggle(menu, button);
    assert.deepEqual(ui.opened(), [menu]);
    ui.clickAt(b[menu === "auto-menu" ? "auto-panel" : "proj-menu"]);
    assert.deepEqual(ui.opened(), [menu]);
    ui.clickAt(b.attention);
    assert.deepEqual(ui.opened(), []);
    assert.equal(ui.state.focused, "");
  });

  test(`${menu}：点进群聊区收起`, () => {
    const ui = menus(), { b } = ui, win = ui.run("window");
    const frame = chatPage("?embed=1", store(), null, true);  // 群聊页在自己的 iframe 里收到按下，告诉外层
    frame.window.parent.postMessage = (data, target) => {
      assert.equal(target, origin);
      win.onmessage({ origin, source: b.chat.contentWindow, data });
    };
    b.chat.contentWindow = frame.window;
    ui.toggle(menu, button);
    win.onmessage({ origin: "http://evil.example", source: b.chat.contentWindow, data: { type: "nexus-press" } });
    win.onmessage({ origin, source: {}, data: { type: "nexus-press" } });
    assert.deepEqual(ui.opened(), [menu]);  // 只认群聊的 iframe
    frame.window.onpointerdown({});
    assert.deepEqual(ui.opened(), []);
    assert.equal(ui.state.focused, "");  // 焦点留在群聊里
  });

  test(`${menu}：按 Esc 收起，焦点回到打开它的按钮；没有打开时 Esc 不动焦点`, () => {
    const ui = menus(), escape = () => ui.run('window.onkeydown({ key: "Escape" })');
    escape();
    assert.equal(ui.state.focused, "");
    ui.toggle(menu, button);
    escape();
    assert.deepEqual(ui.opened(), []);
    assert.equal(ui.state.focused, button);
  });
}

test("同一时间只开一个菜单；换页时都收起；独立打开的群聊页不发消息", () => {
  const ui = menus();
  for (const [menu, button] of [...MENUS, MENUS[0]]) {
    ui.toggle(menu, button);
    assert.deepEqual(ui.opened(), [menu]);
  }
  ui.navigate("#tasks");
  assert.deepEqual(ui.opened(), []);
  assert.equal(chatPage("", store()).window.onpointerdown, undefined);
});

// ---------- 任务详情弹窗 ----------

test("点详情弹窗的遮罩关闭；从里面拖到外面、从外面拖到里面、点内边距都不算", () => {
  const ui = page(), box = ui.boxes.detail, title = ui.boxes["d-title"];
  box.getBoundingClientRect = () => ({ left: 100, right: 900, top: 50, bottom: 650 });
  const out = [20, 300], pad = [105, 300], inner = [400, 300];
  const press = (target, [clientX, clientY]) => box.onpointerdown({ target, clientX, clientY });
  const click = (target, [clientX, clientY]) => box.onclick({ target, clientX, clientY });
  box.showModal();
  press(title, inner); click(box, out);  // 在弹窗里按下、拖到外面松开：浏览器把 click 发给弹窗
  assert.ok(box.open);
  press(box, out); click(box, inner);
  assert.ok(box.open);
  press(box, pad); click(box, pad);
  assert.ok(box.open);
  press(title, inner); click(title, inner);
  assert.ok(box.open);
  click(title, [0, 0]);  // 键盘按按钮时坐标是 0
  assert.ok(box.open);
  for (const spot of [out, [950, 300], [400, 10], [400, 700]]) {
    box.showModal();
    press(box, spot); click(box, spot);
    assert.equal(box.open, false, String(spot));
  }
});

test("带填写内容或需要确认的弹窗不响应点遮罩", () => {
  const { boxes } = page(), dialogs = Array.from(html.matchAll(/<dialog id="([\w-]+)"/g), (m) => m[1]);
  assert.ok(dialogs.length > 5);
  for (const id of dialogs) {
    const listens = !!(boxes[id].onclick || boxes[id].onpointerdown);
    assert.equal(listens, id === "detail", id);
  }
  assert.doesNotMatch(html, /closedby=/);
});

// ---------- 强调色悬停、滚动条、顶栏名称 ----------

test("五种主题和六种强调色下，主按钮平时和悬停的文字对比度都不低于 4.5:1，悬停有变化，两页一致", () => {
  const accents = page().run("[...accentInk.keys()].join()").split(",");
  assert.equal(accents.length, 6);
  for (const theme of ["light", "dark", "midnight", "cyber", "contrast"]) for (const accent of ["theme", ...accents]) {
    const saved = store({ "nexus:theme": theme, "nexus:accent": accent });
    const [mine, other] = [page("", saved).root, chatPage("", saved).root].map((root) => {
      assert.equal(root.dataset.theme, theme);
      return ["accent", "accent-hover", "on-accent"].map((key) => root.style["--" + key] || colors[theme][key]);
    });
    assert.deepEqual(mine, other);
    const [normal, hover, ink] = mine;
    assert.notEqual(normal.toLowerCase(), hover.toLowerCase(), `${theme} ${accent}`);
    for (const color of [normal, hover]) assert.ok(contrast(color, ink) >= 4.5, `${theme} ${accent} ${color} ${ink}`);
  }
  assert.match(styles(html), /\.btn\.primary:hover:enabled \{ background: var\(--accent-hover\); color: var\(--on-accent\); \}/);
  assert.match(styles(chat), /button\.primary:hover:enabled \{ background: var\(--accent-hover\);[^}]*color: var\(--on-accent\); \}/);
});

test("两页滚动条样式相同；滑块和会滚动的各种底色对比度不低于 3:1", () => {
  const bars = (source) => styles(source).match(/^ {2}::-webkit-scrollbar.*$/gm);
  assert.equal(bars(html).length, 3);
  assert.deepEqual(bars(html), bars(chat));
  assert.match(bars(html)[2], /background: var\(--border-strong\)/);
  for (const [theme, vars] of Object.entries(colors)) for (const key of ["bg", "sidebar", "card", "code-bg"])
    assert.ok(contrast(vars["border-strong"], vars[key]) >= 3, `${theme} ${key}`);
});

test("独立群聊页顶栏写「RelayTern 接力燕鸥」", () => {
  assert.match(chat, /<h1 class="brand-title"><span>RelayTern 接力燕鸥<\/span>/);
  assert.doesNotMatch(chat, /AI NEXUS|V4\.0/);
});

// ---------- 设置页的左栏 ----------

function open({ saved = store(), hash = "", width = 1440, media } = {}) {
  const ui = page(hash, saved, true, media), b = ui.boxes;
  b.app.clientWidth = width;
  ui.run(`window.innerWidth = ${width}; window.onresize()`);
  const fire = (target, type, clientX, buttons = 1) => target["on" + type]({ pointerId: 1, isPrimary: true, button: 0, buttons, clientX, clientY: 0 });
  const drag = (target, from, to, end = true) => {
    fire(target, "pointerdown", from);
    fire(target, "pointermove", to);
    if (end) fire(target, "pointerup", to, 0);
  };
  const has = (name) => b.app.className.split(" ").includes(name);
  const left = () => has("left-collapsed") ? 0 : has("left-sized") ? parseInt(b.app.style["--left-w"], 10) : 220;
  return { ...ui, b, saved, drag, fire, has, left };
}

test("设置页只有设置自己的分类导航：工作区左栏隐藏，离开后恢复", () => {
  const ui = open({ hash: "#settings" }), { b } = ui, sidebars = ["workspace", "task-sidebar", "git-sidebar", "security-sidebar", "settings-sidebar"];
  const shown = () => sidebars.filter((id) => !b[id].hidden);
  assert.deepEqual(shown(), ["settings-sidebar"]);
  assert.equal(b["left-handle"]["aria-controls"], "settings-sidebar");
  assert.equal(b["left-bar"]["aria-controls"], "settings-sidebar");
  assert.ok(!b["left-edge"].hidden && b["right-edge"].hidden);
  for (const [hash, id] of [["#", "workspace"], ["#settings", "settings-sidebar"], ["#tasks", "task-sidebar"], ["#projects", "workspace"]]) {
    ui.navigate(hash);
    assert.deepEqual(shown(), [id], hash);
  }
  const aside = html.match(/<aside class="left" id="settings-sidebar"[^>]*>([\s\S]*?)<\/aside>/)[1];
  assert.match(aside, /<nav class="list" id="settings-nav" aria-label="设置分类">/);
  assert.doesNotMatch(html.match(/<main id="settings-view" hidden>([\s\S]*?)<\/main>/)[1], /<nav/);
  assert.match(styles(html), /#settings-view:not\(\[hidden\]\) \{ grid-column: 2 \/ -1; display: grid; grid-template-columns: minmax\(0, 1fr\);/);
});

test("设置页里拖动、收起、展开和刷新后都可用，不影响其他页面的宽度和收起状态", () => {
  const ui = open(), { b, saved } = ui;
  ui.drag(b["left-bar"], 220, 300);
  ui.navigate("#settings");
  assert.equal(ui.left(), 220);
  ui.drag(b["left-bar"], 220, 260);
  assert.equal(ui.left(), 260);
  ui.drag(b["left-handle"], 260, 280);
  assert.equal(ui.left(), 280);
  b["left-handle"].onclick({ detail: 1 });  // 拖完箭头松开时的点击不算
  assert.equal(ui.left(), 280);
  b["left-handle"].click();
  assert.equal(ui.left(), 0);
  assert.equal(b["left-handle"]["aria-expanded"], "false");
  assert.ok(ui.has("animate"));

  const again = open({ saved, hash: "#settings" });  // 刷新后仍是收起的，还能展开
  assert.equal(again.left(), 0);
  again.b["left-handle"].click();
  assert.equal(again.left(), 280);
  assert.equal(open({ saved, hash: "#settings" }).left(), 280);

  ui.navigate("#");  // 离开设置：回到工作区左栏自己的宽度和展开状态，不播放动画
  assert.equal(ui.left(), 300);
  assert.ok(!ui.has("animate"));
  assert.deepEqual([saved.data.get("nexus:v5:left-width"), saved.data.get("nexus:v5:left")], ["300", undefined]);

  b["left-handle"].click();  // 反过来：工作区收起，设置的导航照常显示
  assert.equal(ui.left(), 0);
  ui.navigate("#settings");
  assert.equal(open({ saved, hash: "#settings" }).left(), 280);
  ui.navigate("#git");
  assert.equal(ui.left(), 0);
});

test("设置页：双击恢复默认只改设置导航；拖到一半换页时取消，两边记住的宽度都不变", () => {
  const ui = open({ saved: store({ "nexus:v5:left-width": "300", "nexus:v5:settings-width": "350" }), hash: "#settings" }), { b, saved } = ui;
  assert.equal(ui.left(), 350);
  ui.drag(b["left-bar"], 350, 390, false);
  assert.equal(ui.left(), 390);
  ui.navigate("#");
  assert.equal(ui.left(), 300);
  ui.fire(b["left-bar"], "pointermove", 200);
  ui.fire(b["left-bar"], "pointerup", 200, 0);
  assert.equal(ui.left(), 300);
  ui.navigate("#settings");
  assert.equal(ui.left(), 350);
  b["left-bar"].ondblclick();
  assert.equal(ui.left(), 220);
  assert.deepEqual([saved.data.get("nexus:v5:left-width"), saved.data.get("nexus:v5:settings-width")], ["300", "default"]);
  assert.equal(open({ saved: store({ "nexus:v5:settings-width": "9999" }), hash: "#settings" }).left(), 220);
});

// ---------- 摘要条的头像 ----------

const time = (min) => new Date(Date.parse("2026-01-01T09:00:00+00:00") + min * 60000).toISOString();
const flow = [["human", null, "todo"], ["claude", "todo", "doing"], ["claude", "doing", "review"], ["codex", "review", "reviewing"],
  ["codex", "reviewing", "todo"], ["claude", "todo", "doing"], ["claude", "doing", "review"], ["codex", "review", "reviewing"], ["codex", "reviewing", "approve"]];
const events = flow.map(([actor, from_status, to_status], i) => ({ id: i + 1, actor, action: "", from_status, to_status, created_at: time(i * 10) }));

function mini(status, count, { auto = {}, ...more } = {}) {
  const ui = open({ saved: store({ "nexus:v5:right": "closed", ...more.entries }), ...more });
  ui.show(status, auto);
  ui.run(`D = ${JSON.stringify({ task: { id: 7 }, events: events.slice(0, count), notes: [] })}; render()`);
  const items = () => Array.from(ui.b["mini-trail"].children);
  return { ...ui, items, codes: () => items().map(ui.text).join(" "), current: () => items().filter((li) => li["aria-current"] === "step").map(ui.text) };
}

test("摘要条按顺序列出任务经过谁，当前的加粗描边，悬停和读屏有文字", () => {
  const ui = mini("approve", 9, { width: 2400 });
  assert.equal(ui.codes(), "你 CL CX CL CX 你");
  assert.deepEqual(ui.items().map((li) => li["aria-current"] === "step"), [false, false, false, false, false, true]);
  assert.match(ui.items()[1].title, /^Claude 首次实现，.* 开始，用时 10 分$/);
  assert.match(ui.items()[2].title, /^Codex 第 1 轮打回，/);
  assert.match(ui.items()[5].title, /现在在这一步$/);
  for (const li of ui.items()) {
    const [av] = li.children;
    assert.deepEqual([av.role, av["aria-label"]], ["img", li.title]);
  }
  assert.equal(ui.items()[1].children[0].style.background, "var(--claude-bg)");
  assert.equal(ui.b["mini-trail"]["aria-label"], "任务依次经过");
  assert.match(html, /<ol class="mini-trail" id="mini-trail"><\/ol>/);
  assert.match(styles(html), /\.mini-trail \[aria-current\] \.q-av \{ outline: 2px solid var\(--heading\);/);

  assert.deepEqual([mini("doing", 2).codes(), mini("doing", 2).current()], ["你 CL", ["CL"]]);
  const testing = mini("approve", 9, { width: 2400, auto: { running: { task: "T-007", agent: "nexus", role: "test", round: 1, since: time(85) } } });
  assert.deepEqual([testing.codes(), testing.current()], ["你 CL CX CL CX 测", ["测"]]);  // 全量测试由 Nexus 运行，还没轮到你
  assert.match(testing.items()[5].title, /^RelayTern 运行全量测试/);
});

test("连着几步是同一个人时合成一个头像，文字都保留", () => {
  const ui = page(), step = (a, f, k = "past") => ({ a, who: a, n: f, f, k, evs: [] });
  ui.run(`var people = trailPeople(${JSON.stringify([step("human", "创建"), step("human", "解除阻塞"), step("claude", "实现中", "now"), step("codex", "评审", "next")])})`);
  assert.deepEqual(JSON.parse(ui.run("JSON.stringify(people)")).map((p) => [p.who, p.says.length, p.now]), [["human", 2, false], ["claude", 1, true]]);
});

test("放不下时只留最近几个，至少留当前一个；变宽、收起左栏后重新算", () => {
  const all = "你 CL CX CL CX 你", ui = mini("approve", 9, { width: 1200, entries: { "nexus:v5:left-width": "400", "nexus:fontSize": "18" } });
  const few = ui.items().length;
  assert.ok(few >= 1 && few < 6, String(few));
  assert.ok(all.endsWith(ui.codes()));
  assert.deepEqual(ui.current(), ["你"]);
  assert.equal(ui.b["mini-trail"]["aria-label"], `任务依次经过（共 6 个，只显示最近 ${few} 个）`);
  ui.b["left-handle"].click();
  assert.ok(ui.items().length > few);
  ui.b.app.clientWidth = 1900;
  ui.run("window.innerWidth = 1900; window.onresize()");
  assert.equal(ui.codes(), all);
  // 各种宽度和字号下，头像加上其余各项的估计宽度不超过摘要条，标题至少还有 120px
  for (const width of [1200, 1280, 1440, 1920]) for (const size of [12, 14, 16, 18]) {
    const one = mini("approve", 9, { width, entries: { "nexus:fontSize": String(size) } }), n = one.items().length, scale = size / 14;
    const rest = (one.run('textWide("T-007") + textWide("● 等你确认")') + 156 + 120 + 80) * scale + 60 + n * (20 * scale + 8);
    assert.ok(n === 1 || rest <= width - 220 - 28 - 20 - 16 - 8, `${width} ${size} ${n}`);
    assert.deepEqual(one.current(), ["你"]);
  }
});

test("右栏展开时没有摘要条；滚动条和头像在宽屏默认字号下也照常", () => {
  const ui = mini("approve", 9, { entries: { "nexus:v5:right": "open" } });
  assert.ok(ui.b.mini.hidden);
  ui.b["right-handle"].click();
  assert.ok(!ui.b.mini.hidden && ui.items().length > 0);
  const wide = mini("approve", 9, { width: 1920, media: system(false, true).matchMedia });
  assert.equal(wide.codes(), "你 CL CX CL CX 你");
  assert.equal(mediaBlocks(styles(html), "@media (min-width: 1200px)").join("").includes(".mini-trail"), false);
});
