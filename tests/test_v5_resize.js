// node --test tests/test_v5_resize.js
// T-084：左右栏拖动调宽。这里没有浏览器，窗口宽度由测试写进 clientWidth / innerWidth，指针事件直接交给分隔线和箭头。
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { html, page, styles, mediaBlocks, system } = require("./v5_dom");

const css = styles(html).replace(/\/\*[\s\S]*?\*\//g, ""), panes = mediaBlocks(css, "@media (min-width: 1200px)").find((b) => b.includes("pane-bar"));

function storage(entries = {}) {
  const data = new Map(Object.entries(entries));
  return { data, getItem: (key) => data.get(key) ?? null, setItem: (key, value) => data.set(key, value) };
}

function open({ store = storage(), width = 1440, hash = "", media } = {}) {
  const ui = page(hash, store, true, media), b = ui.boxes;
  const resize = (w) => { b.app.clientWidth = w; ui.run(`window.innerWidth = ${w}; window.onresize()`); };
  resize(width);
  const fire = (target, type, x = 0, more = {}) => target["on" + type]({ pointerId: 1, isPrimary: true, button: 0, buttons: 1, clientX: x, clientY: 0, ...more });
  const drag = (target, from, to, end = "pointerup") => {
    fire(target, "pointerdown", from);
    fire(target, "pointermove", to);
    if (end) fire(target, end, to, { buttons: 0 });
  };
  const key = (side, name, more = {}) => {
    let prevented = false;
    b[side + "-bar"].onkeydown({ key: name, preventDefault() { prevented = true; }, ...more });
    return prevented;
  };
  const escape = () => ui.run('window.onkeydown({ key: "Escape", preventDefault() {} })');
  const has = (name) => b.app.className.split(" ").includes(name);
  // 页面上实际的 [左栏, 右栏]：按样式里的优先级，收起 > --left-w > 默认值
  const columns = () => ["left", "right"].map((side) => {
    if (has(side + "-collapsed")) return 0;
    if (has(side + "-sized")) return parseInt(b.app.style[`--${side}-w`], 10);
    return { left: [220, 264], right: [340, 420] }[side][media?.("(min-width: 1920px)").matches ? 1 : 0];
  });
  return { ...ui, b, store, resize, fire, drag, key, escape, has, columns, saved: (side) => store.data.get(`nexus:v5:${side}-width`) };
}

test("拖动分隔线立即改变宽度，松开后记住；没拖过时是默认宽度，两栏分别记", () => {
  const ui = open(), { b } = ui;
  assert.deepEqual(ui.columns(), [220, 340]);
  assert.ok(!ui.has("left-sized") && !ui.has("right-sized"));  // 没拖过时用样式里的默认值
  ui.fire(b["left-bar"], "pointerdown", 220);
  assert.equal(b["left-bar"].captured, 1);
  ui.fire(b["left-bar"], "pointermove", 250);
  assert.deepEqual(ui.columns(), [250, 340]);  // 松开前就已经跟上
  assert.equal(ui.saved("left"), undefined);
  assert.match(b["left-edge"].className, /\bdragging\b/);
  ui.fire(b["left-bar"], "pointermove", 280.4);
  ui.fire(b["left-bar"], "pointerup", 280.4, { buttons: 0 });
  assert.deepEqual(ui.columns(), [280, 340]);
  assert.equal(ui.saved("left"), "280");
  assert.equal(ui.saved("right"), undefined);
  assert.doesNotMatch(b["left-edge"].className, /dragging/);
  ui.fire(b["left-bar"], "pointermove", 390, { buttons: 0 });  // 松开以后只是经过
  assert.deepEqual(ui.columns(), [280, 340]);
  ui.drag(b["right-bar"], 1100, 1000);  // 右栏的分隔线往左拖是变宽
  assert.deepEqual(ui.columns(), [280, 440]);
  assert.equal(ui.saved("right"), "440");
});

test("上下限：左栏 180 到 400，右栏 300 到 640；中栏不少于 520", () => {
  const ui = open({ width: 1800 }), { b } = ui;
  ui.drag(b["left-bar"], 220, -900);
  assert.equal(ui.columns()[0], 180);
  ui.drag(b["left-bar"], 180, 1700);
  assert.equal(ui.columns()[0], 400);
  ui.drag(b["right-bar"], 1460, 5000);
  assert.equal(ui.columns()[1], 300);
  ui.drag(b["right-bar"], 1500, 0);
  assert.equal(ui.columns()[1], 640);
  // 窗口窄时先碰到中栏的下限：拖的那一栏停住，另一栏不动
  const narrow = open({ width: 1200 });
  narrow.drag(narrow.b["left-bar"], 220, 900);
  assert.deepEqual(narrow.columns(), [340, 340]);
  narrow.drag(narrow.b["left-bar"], 340, 260);
  narrow.drag(narrow.b["right-bar"], 860, 0);
  assert.deepEqual(narrow.columns(), [260, 420]);
  for (const width of [1200, 1280, 1366, 1440, 1600, 1919, 2560]) for (const [first, second] of [["left", "right"], ["right", "left"]]) {
    const each = open({ width });
    each.drag(each.b[first + "-bar"], 0, first === "left" ? 9999 : -9999);
    each.drag(each.b[second + "-bar"], 0, second === "left" ? 9999 : -9999);
    const [left, right] = each.columns();
    assert.ok(width - left - right >= 520, `${width} ${first}`);
    assert.ok(left >= 180 && left <= 400 && right >= 300 && right <= 640);
  }
  assert.match(css, /grid-template-columns: var\(--lw\) minmax\(520px, 1fr\) var\(--rw\);/);
});

test("双击分隔线恢复默认，刷新后仍是默认；宽屏恢复到宽屏的默认宽度", () => {
  const ui = open(), { b, store } = ui;
  ui.drag(b["left-bar"], 220, 300);
  ui.drag(b["right-bar"], 1100, 1050);
  assert.deepEqual(ui.columns(), [300, 390]);
  b["left-bar"].ondblclick();
  assert.deepEqual(ui.columns(), [220, 390]);
  assert.deepEqual(open({ store }).columns(), [220, 390]);
  b["right-bar"].ondblclick();
  assert.deepEqual(open({ store }).columns(), [220, 340]);

  const os = system(false, true), wide = open({ width: 1920, media: os.matchMedia });
  assert.deepEqual(wide.columns(), [264, 420]);
  assert.equal(wide.b["left-bar"]["aria-valuenow"], "264");
  wide.drag(wide.b["left-bar"], 264, 330);
  assert.deepEqual(wide.columns(), [330, 420]);
  wide.b["left-bar"].ondblclick();
  assert.deepEqual(wide.columns(), [264, 420]);
  os.setWide(false);  // 跨过断点时没拖过的一栏跟着换默认值
  assert.equal(wide.b["right-bar"]["aria-valuenow"], "340");
});

test("脚本里的默认宽度和样式里的相同", () => {
  const size = JSON.parse(page().run("JSON.stringify(PANE_SIZE)"));
  const [base, wide] = [css.match(/\n\s*\.app \{ --lw: (\d+)px; --rw: (\d+)px; position/), mediaBlocks(css, "@media (min-width: 1920px)")[0].match(/\.app \{ --lw: (\d+)px; --rw: (\d+)px; \}/)];
  assert.deepEqual([size.left.base, size.right.base], base.slice(1).map(Number));
  assert.deepEqual([size.left.wide, size.right.wide], wide.slice(1).map(Number));
});

test("刷新和切换页面后保持；左栏宽度除设置页外都一致", () => {  // 设置页的左栏另记，见 test_v5_details.js
  const ui = open({ hash: "#tasks" }), { b, store } = ui;
  ui.drag(b["left-bar"], 220, 310);
  for (const hash of ["#git", "#security", "#projects", "#", "#tasks"]) {
    ui.navigate(hash);
    assert.equal(ui.columns()[0], 310, hash);
  }
  for (const [hash, sidebar] of [["", "workspace"], ["#tasks", "task-sidebar"], ["#git", "git-sidebar"], ["#security", "security-sidebar"], ["#projects", "workspace"]]) {
    const reload = open({ store, hash });
    assert.deepEqual(reload.columns(), [310, 340], hash);
    assert.equal(reload.b["left-bar"]["aria-controls"], sidebar, hash);
    assert.ok(!reload.has("animate"));
  }
});

test("收起后不能拖，展开时回到原来的宽度", () => {
  const ui = open(), { b, store } = ui;
  ui.drag(b["left-bar"], 220, 300);
  ui.drag(b["right-bar"], 1100, 1000);
  for (const [side, now] of [["left", [0, 440]], ["right", [300, 0]]]) {
    b[side + "-handle"].click();
    assert.deepEqual(ui.columns(), now);
    assert.ok(b[side + "-bar"].hidden);  // 收起后分隔线不能聚焦，读屏也不念
    ui.drag(b[side + "-handle"], 0, 100);
    assert.deepEqual(ui.columns(), now);
    assert.deepEqual(open({ store }).columns(), now);
    b[side + "-handle"].click();
    assert.deepEqual(ui.columns(), [300, 440]);
    assert.ok(!b[side + "-bar"].hidden);
  }
  assert.deepEqual([ui.saved("left"), ui.saved("right")], ["300", "440"]);
  assert.ok(panes.indexOf(".app.left-sized") < panes.indexOf(".app.left-collapsed {"));  // 优先级相同，收起规则写在后面才生效
  assert.ok(panes.indexOf(".app.right-sized") < panes.indexOf(".app.right-collapsed {"));
});

test("窗口变窄放不下时临时缩小，记住的数值不变，变宽后恢复", () => {
  const ui = open({ width: 1800, store: storage({ "nexus:v5:left-width": "400", "nexus:v5:right-width": "640" }) });
  assert.deepEqual(ui.columns(), [400, 640]);
  for (const [width, expected] of [[1500, [400, 580]], [1220, [400, 300]], [1200, [380, 300]], [1560, [400, 640]]]) {
    ui.b.app.className += " animate";
    ui.resize(width);
    assert.deepEqual(ui.columns(), expected, `${width}`);
    assert.ok(width - expected[0] - expected[1] >= 520);
    assert.ok(!ui.has("animate"));  // 跟着窗口变，不做过渡
    assert.deepEqual([ui.saved("left"), ui.saved("right")], ["400", "640"]);
  }
  ui.resize(1300);
  ui.fire(ui.b["right-bar"], "pointerdown", 900);  // 只按一下，或拖回原处，都不把临时的宽度记下来
  ui.fire(ui.b["right-bar"], "pointerup", 900, { buttons: 0 });
  ui.fire(ui.b["right-bar"], "pointerdown", 900);
  ui.fire(ui.b["right-bar"], "pointermove", 950);
  ui.fire(ui.b["right-bar"], "pointermove", 900);
  ui.fire(ui.b["right-bar"], "pointerup", 900, { buttons: 0 });
  assert.equal(ui.saved("right"), "640");
  ui.resize(1800);
  assert.deepEqual(ui.columns(), [400, 640]);
});

test("点箭头仍是收起和展开；移动超过 4px 算拖动，松开时不收起", () => {
  for (const [side, sign] of [["left", 1], ["right", -1]]) {
    const ui = open(), handle = ui.b[side + "-handle"], at = side === "left" ? 0 : 1, start = ui.columns()[at];
    const release = (x) => { ui.fire(handle, "pointerup", x, { buttons: 0 }); handle.click(); };  // 浏览器在松开后再触发 click
    ui.fire(handle, "pointerdown", 500);
    ui.fire(handle, "pointermove", 500 + 4 * sign);  // 手抖 4px 以内还是点击
    assert.equal(ui.columns()[at], start);
    release(500 + 4 * sign);
    assert.ok(ui.has(side + "-collapsed"));
    ui.fire(handle, "pointerdown", 500);
    release(500);
    assert.ok(!ui.has(side + "-collapsed"));

    ui.fire(handle, "pointerdown", 500);
    assert.equal(handle.captured, 1);
    ui.fire(handle, "pointermove", 500 + 5 * sign);
    assert.equal(ui.columns()[at], start + 5);
    ui.fire(handle, "pointermove", 500 + 40 * sign);
    release(500 + 40 * sign);
    assert.ok(!ui.has(side + "-collapsed"));
    assert.equal(ui.columns()[at], start + 40);
    assert.equal(ui.saved(side), String(start + 40));

    ui.fire(handle, "pointerdown", 500);  // 拖完以后再点一次照常收起
    release(500);
    assert.ok(ui.has(side + "-collapsed"));
    handle.click();
    // 拖动后没有等到 click（在别处松开）时，用键盘按箭头仍然有效
    ui.drag(handle, 500, 500 + 20 * sign);
    handle.onclick({ detail: 0 });
    assert.ok(ui.has(side + "-collapsed"));
  }
});

test("Esc 取消拖动，回到拖动前的宽度，之后的移动和松开都不再起作用", () => {
  const ui = open(), { b } = ui;
  let focused = 0;
  b["left-bar"].focus = () => focused++;
  ui.drag(b["left-bar"], 220, 300, null);
  assert.equal(focused, 1);  // 焦点从群聊的 iframe 回到本页，才收得到 Esc
  assert.equal(ui.columns()[0], 300);
  ui.escape();
  assert.equal(ui.columns()[0], 220);
  assert.ok(!ui.has("left-sized"));
  assert.doesNotMatch(b["left-edge"].className, /dragging/);
  ui.fire(b["left-bar"], "pointermove", 380);
  ui.fire(b["left-bar"], "pointerup", 380, { buttons: 0 });
  assert.equal(ui.columns()[0], 220);
  assert.equal(ui.saved("left"), undefined);

  ui.drag(b["left-bar"], 220, 260);
  ui.drag(b["left-handle"], 260, 390, null);  // 拖箭头时取消：松开也不收起
  ui.escape();
  ui.fire(b["left-handle"], "pointerup", 390, { buttons: 0 });
  b["left-handle"].click();
  assert.deepEqual(ui.columns(), [260, 340]);
  assert.equal(ui.saved("left"), "260");
});

test("指针被取消、失去捕获或漏掉松开事件时正常结束，之后还能再拖", () => {
  for (const type of ["pointercancel", "lostpointercapture"]) {
    const ui = open(), bar = ui.b["right-bar"];
    ui.drag(bar, 1100, 1040, null);
    ui.fire(bar, type, 0, { pointerId: 2 });  // 别的手指
    ui.fire(bar, "pointermove", 0, { pointerId: 2 });
    assert.equal(ui.columns()[1], 400);
    ui.fire(bar, type, 0);  // 取消事件的坐标没有意义，不能拿来算宽度
    assert.equal(ui.columns()[1], 400, type);
    assert.equal(ui.saved("right"), "400");
    assert.doesNotMatch(ui.b["right-edge"].className, /dragging/);
    ui.fire(bar, "pointermove", 900);
    assert.equal(ui.columns()[1], 400);
    ui.drag(bar, 1040, 1060);
    assert.equal(ui.columns()[1], 380);
  }
  const ui = open(), bar = ui.b["left-bar"];
  ui.drag(bar, 220, 300, null);
  ui.fire(bar, "pointermove", 350, { buttons: 0 });
  assert.equal(ui.columns()[0], 300);
  assert.equal(ui.saved("left"), "300");
  ui.fire(bar, "pointerdown", 300, { button: 2 });  // 右键不拖
  ui.fire(bar, "pointermove", 350);
  assert.equal(ui.columns()[0], 300);
});

test("键盘：方向键每次移动分隔线 16px 并记住，Home 恢复默认，不越过上下限", () => {
  const ui = open({ width: 1800 });
  assert.ok(ui.key("left", "ArrowRight"));
  assert.ok(ui.key("left", "ArrowRight"));
  assert.ok(ui.key("left", "ArrowLeft"));
  assert.deepEqual(ui.columns(), [236, 340]);
  assert.equal(ui.saved("left"), "236");
  ui.key("right", "ArrowLeft");  // 右栏的分隔线往左，右栏变宽
  assert.deepEqual(ui.columns(), [236, 356]);
  for (let i = 0; i < 30; i++) { ui.key("left", "ArrowLeft"); ui.key("right", "ArrowRight"); }
  assert.deepEqual(ui.columns(), [180, 300]);
  for (let i = 0; i < 30; i++) { ui.key("left", "ArrowRight"); ui.key("right", "ArrowLeft"); }
  assert.deepEqual(ui.columns(), [400, 640]);
  assert.ok(ui.key("left", "Home") && ui.key("right", "Home"));
  assert.deepEqual(ui.columns(), [220, 340]);
  assert.deepEqual(open({ store: ui.store }).columns(), [220, 340]);
  assert.ok(!ui.key("left", "ArrowRight", { altKey: true }));  // 浏览器自己的快捷键不拦
  assert.ok(!ui.key("left", "Tab") && !ui.key("left", "a"));
  assert.deepEqual(ui.columns(), [220, 340]);
});

test("读屏：分隔线可以聚焦，念得出名称、当前宽度和范围", () => {
  for (const [side, name, min, max, now] of [["left", "左栏宽度", 180, 400, 220], ["right", "右栏宽度", 300, 640, 340]]) {
    const markup = html.match(new RegExp(`<div class="pane-bar" id="${side}-bar"[^>]*>`))[0];
    for (const attr of ['role="separator"', 'tabindex="0"', 'aria-orientation="vertical"', `aria-label="${name}"`, `aria-valuemin="${min}"`,
      `aria-valuemax="${max}"`, `aria-valuenow="${now}"`]) assert.ok(markup.includes(attr), attr);
    const ui = open({ width: 1800 }), bar = ui.b[side + "-bar"];
    ui.key(side, side === "left" ? "ArrowRight" : "ArrowLeft");
    assert.deepEqual([bar["aria-valuenow"], bar["aria-valuemax"], bar["aria-valuetext"]], [String(now + 16), String(max), `${now + 16} 像素`]);
  }
  const ui = open({ width: 1200 });  // 窗口窄时念实际能拖到的上限
  assert.equal(ui.b["left-bar"]["aria-valuemax"], "340");
});

test("存了无效数值时用默认宽度，之后照常调整和记住", () => {
  for (const v of ["", "abc", "NaN", "-300", "179", "9999", "300px", "3e2", "250.5", "null"]) {
    const ui = open({ store: storage({ "nexus:v5:left-width": v, "nexus:v5:right-width": v }) });
    assert.deepEqual(ui.columns(), [220, 340], v);
    ui.drag(ui.b["left-bar"], 220, 300);
    ui.key("right", "ArrowLeft");
    assert.deepEqual(ui.columns(), [300, 356]);
    assert.deepEqual([ui.saved("left"), ui.saved("right")], ["300", "356"]);
    ui.b["left-bar"].ondblclick();
    assert.deepEqual(ui.columns(), [220, 356]);
  }
});

test("存储读写失败时用默认宽度，页面照常可用", () => {
  const fail = () => { throw Error("禁止存储"); };
  const os = system(false, true), ui = open({ store: { getItem: fail, setItem: fail }, width: 1920, media: os.matchMedia }), { b } = ui;
  assert.deepEqual(ui.columns(), [264, 420]);
  for (let i = 0; i < 2; i++) {  // 失败以后还能再拖
    ui.drag(b["left-bar"], 264, 330, null);
    assert.deepEqual(ui.columns(), [330, 420]);  // 拖动中照样跟随
    ui.fire(b["left-bar"], "pointerup", 330, { buttons: 0 });
    assert.deepEqual(ui.columns(), [264, 420]);  // 松开时记不住，回到默认
    assert.doesNotMatch(b["left-edge"].className, /dragging/);
  }
  ui.key("right", "ArrowLeft");
  assert.deepEqual(ui.columns(), [264, 420]);
  assert.equal(b["right-bar"]["aria-valuenow"], "420");
  b["left-bar"].ondblclick();
  ui.key("right", "Home");
  assert.deepEqual(ui.columns(), [264, 420]);
  b["left-handle"].click();
  assert.deepEqual(ui.columns(), [0, 420]);
  b["left-handle"].click();
  os.setWide(false);  // 回到的是随屏宽变化的默认值，不是当时的数值
  ui.resize(1440);
  assert.deepEqual(ui.columns(), [220, 340]);
  assert.deepEqual([b["left-bar"]["aria-valuenow"], b["right-bar"]["aria-valuenow"]], ["220", "340"]);

  // 读得到、写不进：只有正在调的一栏回到默认，另一栏仍用记住的宽度
  const full = open({ store: { ...storage({ "nexus:v5:left-width": "300", "nexus:v5:right-width": "400" }), setItem: fail } });
  assert.deepEqual(full.columns(), [300, 400]);
  full.drag(full.b["left-bar"], 300, 350);
  assert.deepEqual(full.columns(), [220, 400]);
  full.key("right", "ArrowLeft");
  assert.deepEqual(full.columns(), [220, 340]);

  const none = page().boxes;  // 没有 localStorage
  assert.equal(none["left-bar"]["aria-valuenow"], "220");
});

test("1200px 以下的单列布局不能拖；拖动中变成单列时取消", () => {
  const ui = open({ width: 1199 }), { b } = ui;
  for (const target of [b["left-bar"], b["left-handle"], b["right-bar"]]) ui.drag(target, 300, 400);
  assert.equal(ui.store.data.size, 0);
  const outside = mediaBlocks(css, "@media (min-width: 1200px)").reduce((rest, block) => rest.replace(block, ""), css);
  assert.doesNotMatch(outside, /pane-bar|-sized/);
  assert.match(outside, /\.pane-edge \{ display: none; \}/);
  ui.resize(1440);
  ui.drag(b["left-bar"], 220, 300, null);
  ui.resize(1000);
  ui.resize(1440);
  assert.deepEqual(ui.columns(), [220, 340]);
  assert.equal(ui.store.data.size, 0);
});

test("拖动时没有过渡、不选中文字、不被 iframe 截走；分隔线有左右箭头光标和高亮，触摸不会变成滚动", () => {
  const ui = open(), { b } = ui;
  b["right-handle"].click();
  b["right-handle"].click();
  assert.ok(ui.has("animate"));
  ui.drag(b["left-bar"], 220, 240, null);
  assert.ok(!ui.has("animate"));
  assert.match(panes, /\.pane-bar \{[^}]*cursor: ew-resize; touch-action: none; user-select: none; \}/);
  assert.match(panes, /\.pane-handle \{ touch-action: none; \}/);
  assert.match(panes, /\.pane-edge\.dragging::before \{ background: var\(--link\); \}/);
  assert.match(panes, /\.pane-edge:hover::before/);
  assert.match(panes, /\.app:has\(> \.pane-edge\.dragging\) \{ user-select: none;/);
  assert.match(panes, /\.app:has\(> \.pane-edge\.dragging\) iframe \{ pointer-events: none; \}/);
});

test("右栏变宽或变窄后，接力线的步骤名和时间按新宽度重排，不重叠", () => {
  const at = (min) => new Date(Date.parse("2026-01-01T09:00:00+00:00") + min * 60000).toISOString();
  const flow = [["human", null, "todo"], ["claude", "todo", "doing"], ["claude", "doing", "review"], ["codex", "review", "reviewing"],
    ["codex", "reviewing", "todo"], ["claude", "todo", "doing"], ["claude", "doing", "review"], ["codex", "review", "reviewing"], ["codex", "reviewing", "approve"]];
  const events = flow.map(([actor, from_status, to_status], id) => ({ id, actor, action: "", from_status, to_status, created_at: at(id * 10) }));
  const find = (node, name) => typeof node === "string" ? [] : [...(String(node.class || node.className).split(" ").includes(name) ? [node] : []), ...Array.from(node.children).flatMap((n) => find(n, name))];
  for (const size of [14, 18]) {
    const ui = open({ width: 1900 }), bar = ui.b["right-bar"], counts = {};
    ui.root.dataset.size = String(size);
    ui.show("approve");
    ui.run(`D = ${JSON.stringify({ task: { id: 7 }, events, notes: [] })}; render()`);
    let x = 1000;
    for (const width of [300, 340, 420, 520, 640, 300]) {
      const next = x + ui.columns()[1] - width;
      ui.drag(bar, x, next);
      x = next;
      assert.equal(ui.columns()[1], width);
      const scale = size / 14, track = width - 48 - 12 - 72 * scale;
      counts[width] = 0;
      for (const kind of ["step-time", "step-name"]) {
        const spans = find(ui.b.task, kind).map((node) => {
          const w = [...ui.text(node)].reduce((sum, c) => sum + (c > "ÿ" ? 12 : 7), 0) * scale, left = /left:([\d.]+)%/.exec(node.style);
          const from = left ? left[1] / 100 * track : track - w;
          return [from, from + w];
        });
        assert.ok(spans.length, `${size} ${width} ${kind}`);
        counts[width] += spans.length;
        spans.forEach(([from, end], i) => {
          assert.ok(end <= track + .01, `${kind} 超出右边 ${size} ${width}`);
          if (i) assert.ok(from > spans[i - 1][1], `${kind} 重叠 ${size} ${width}`);
        });
      }
    }
    assert.ok(counts[640] > counts[300], `${size} ${JSON.stringify(counts)}`);  // 变宽后写得下更多
  }
});
