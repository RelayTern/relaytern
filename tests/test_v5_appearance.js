// node --test tests/test_v5_appearance.js
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { html, page, chat, origin, storage, system, chatPage, styles, palettes, luminance } = require("./v5_dom");

const colors = palettes(html);
// V6 配色（docs/design/v6-final.md「配色」）：主区底色、主色、面板、分隔线。主色在五套主题里相同。
const expected = {
  light: ["#ffffff", "#6a4bdc", "#ffffff", "#d8dbe0"],
  dark: ["#1a1c20", "#6a4bdc", "#1a1c20", "#2f3339"],
  midnight: ["#0e0f12", "#6a4bdc", "#0e0f12", "#25282e"],
  cyber: ["#0f172b", "#6a4bdc", "#0f172b", "#25304d"],
  contrast: ["#0a0a0a", "#6a4bdc", "#0a0a0a", "#6a6a6a"],
};
const accents = ["#38A3B5", "#6B8CE6", "#9B7BD6", "#35A07E", "#D9A24A", "#8C95A3"];

function settings(store = storage(), os) {
  const ui = page("#settings", store, true, os?.matchMedia);
  const [general, appearance] = ui.boxes["settings-sections"].children;
  assert.doesNotMatch(ui.text(general), /主题/);
  assert.match(ui.text(appearance), /^外观.*颜色主题.*强调色.*界面字号.*预览.*主按钮.*界面语言简体中文English/);
  const buttons = ui.buttons(appearance);
  function choose(value) {
    const button = buttons.find(b => b.value === value);
    assert.ok(button, value);
    button.click();
    assert.equal(button["aria-pressed"], "true");
    return button;
  }
  return { ...ui, choose, options: buttons };
}

// 假 DOM 没有 CSS 引擎。按实际主题选择器取配色，再叠加根节点上的内联覆盖。
function check(root, theme, accent = expected[theme][1], size = 14) {
  assert.equal(root.dataset.theme, theme);
  const palette = colors[theme];
  const value = key => root.style["--" + key] || palette[key];
  assert.equal(value("bg"), expected[theme][0]);
  assert.equal(value("accent"), accent);
  assert.equal(Number(value("fs-scale")), size / 14);
  const ink = value("on-accent");
  assert.match(ink, /^#(000000|ffffff)$/i);
  // 主色白字 5.7:1；自选强调色时主按钮改为黑字，六种颜色都不低于 6:1。悬停色另算，要和平时不同，对比度也要够
  const own = accent !== expected[theme][1], hover = value("accent-hover");
  for (const color of [accent, hover]) {
    const a = luminance(color), b = luminance(ink);
    assert.ok((Math.max(a, b) + .05) / (Math.min(a, b) + .05) >= (own ? 6 : 4.5), [theme, color, ink].join(" "));
  }
  if (own) assert.equal(ink, "#000000");
  const pair = [luminance(accent) + .05, luminance(hover) + .05];
  assert.ok(Math.max(...pair) / Math.min(...pair) >= 1.15, `${theme} ${accent} 悬停 ${hover} 看不出变化`);
  if (!own) assert.equal(hover, palette["accent-hover"]);
  assert.equal(root.dataset.size ?? String(size), String(size));
}

test("设置入口使用闭合齿轮轮廓和中心孔，点击仍打开 #settings", () => {
  const link = html.match(/<a [^>]*id="tab-settings"[^>]*>[\s\S]*?<\/a>/)[0];
  assert.match(link, /<svg [^>]*stroke="currentColor" stroke-width="1.8"/);
  assert.match(link, /<path d="M[^"]+z"/);
  assert.match(link, /<circle cx="12" cy="12" r="[\d.]+"/);
  const ui = page();
  assert.equal(ui.boxes["tab-settings"].href, "#settings");
  ui.boxes["tab-settings"].click();
  assert.equal(ui.location.hash, "#settings");
});

test("六张主题卡片各有缩略图和四个色块，跟随系统实时切换，兼容旧值", () => {
  const os = system(true), store = storage(), ui = settings(store, os);
  check(ui.root, "dark");
  for (const mode of [...Object.keys(expected), "system"]) {
    const theme = mode === "system" ? "light" : mode;
    const sample = ui.choose(mode).children[0];
    assert.equal(sample["data-theme"], theme);
    assert.equal(sample.children[0].className, "mini-board");
    assert.equal(sample.children[1].children.length, 4);
    assert.equal(store.getItem("nexus:theme"), mode);
    check(ui.root, theme);
    check(settings(store, os).root, theme);
  }
  for (const light of [false, true]) {
    os.set(light);
    check(ui.root, light ? "light" : "dark");
    assert.equal(store.getItem("nexus:theme"), "system");
  }
  ui.choose("cyber");
  os.set(false);
  check(ui.root, "cyber");
});

test("每套主题下六个强调色可覆盖和恢复，刷新、切换主题和独立群聊保留选择", () => {
  const store = storage(), ui = settings(store);
  for (const mode of Object.keys(expected)) {
    ui.choose(mode);
    for (const accent of accents) {
      assert.equal(ui.choose(accent).style["--swatch"], accent);
      check(ui.root, mode, accent);
    }
    check(settings(store).root, mode, accents[5]);
    check(chatPage("", store).root, mode, accents[5]);
    ui.choose("theme");
    check(ui.root, mode);
  }
  ui.choose(accents[0]);
  ui.choose("light");
  check(ui.root, "light", accents[0]);
  assert.ok(!ui.options.some(b => ui.text(b) === "主按钮"));  // 预览只是样子，不是能点的按钮（见 test_v5_finish.js）
  assert.deepEqual(ui.calls, []);
});

test("字号缩放涵盖两页的正文、控件、Markdown 和内联样式，刷新后保持", () => {
  const store = storage(), ui = settings(store);
  for (const size of [12, 16, 18, 14]) {
    ui.choose(String(size));
    for (const view of [ui, settings(store), chatPage("", store)]) check(view.root, "dark", undefined, size);
  }
  for (const source of [html, chat]) {
    assert.doesNotMatch(source, /\bfont(?:-size)?:\s*[\d.]+px|\bzoom\s*:/i);
    assert.match(source, /font: calc\(14px \* var\(--fs-scale\)\)/);
  }
});

test("默认字号：没选过的宽屏是 16、窄屏是 14，跨过断点跟着变；选过的一律不改；群聊页和主页面一致", async () => {
  const pressed = ui => ui.options.filter(b => b["aria-pressed"] === "true").map(b => b.value).at(-1);
  const saved = size => { const s = storage(); if (size) s.setItem("nexus:fontSize", size); return s; };
  // [存着的值, 宽屏, 窄屏]：不认识的值按没选过算；特意选了 14 的，宽屏也是 14
  for (const [value, wide, narrow] of [[null, 16, 14], ["18px", 16, 14], ["12", 12, 12], ["14", 14, 14], ["18", 18, 18]]) {
    for (const start of [true, false]) {
      const store = saved(value), os = system(false, start), ui = settings(store, os), alone = chatPage("", store, os);
      const frame = ui.boxes.chat;
      ui.reply({ group: "main", groups: [], members: [] });
      await ui.loadChat("main");
      const inner = chatPage(new URL(frame.src, origin).search, store, system(false, false), true);  // iframe 自己不够宽，听主页面的
      const same = (size, when) => {
        for (const { root } of [ui, alone, inner]) check(root, "dark", undefined, size);
        assert.equal(ui.root.dataset.size, String(size), when);
        assert.equal(pressed(ui), String(size), when);  // 设置页标出的是现在用的字号
      };
      same(start ? wide : narrow, "打开时");
      frame.contentWindow = { postMessage: data => inner.window.onmessage({ origin, source: inner.window.parent, data }) };
      for (const now of [!start, start]) {
        os.setWide(now);
        same(now ? wide : narrow, "跨过断点");
      }
      assert.equal(store.getItem("nexus:fontSize"), value);  // 默认值不写进存储，换到别的屏幕仍按那块屏幕的宽度
    }
  }
  const store = saved(null), os = system(false, true), ui = settings(store, os);
  ui.choose("12");
  os.setWide(false);
  os.setWide(true);
  check(ui.root, "dark", undefined, 12);
  check(settings(store, os).root, "dark", undefined, 12);
  // 写不进存储时等于没选过
  const blocked = settings({ getItem: () => null, setItem() { throw Error("blocked"); } }, os);
  blocked.options.find(b => b.value === "12").click();
  check(blocked.root, "dark", undefined, 16);
  os.setWide(false);
  check(blocked.root, "dark", undefined, 14);
});

test("V6 尺寸：两页字号只用 12 / 13 / 14 / 16 / 24 五级（随界面字号缩放），圆角只用 4 / 8 / 12", () => {
  for (const source of [html, chat]) {
    const css = styles(source);
    const sizes = new Set(Array.from(css.matchAll(/\bfont(?:-size)?:\s*calc\(([\d.]+)px \* var\(--fs-scale\)\)/g), m => m[1]));
    assert.deepEqual([...sizes].sort((a, b) => a - b), ["12", "13", "14", "16", "24"].filter(n => sizes.has(n)));
    assert.ok(sizes.has("12") && sizes.has("13") && sizes.has("14") && sizes.has("16"));
    // 圆角：4 标签和标识方块，8 按钮、输入框、列表行，12 弹窗、菜单和大块底色；进度细条 2，圆点和转圈 50%，开关是胶囊形（高 20 圆角 10）
    const radii = Array.from(css.replace(/\.auto-switch \{[^}]*\}/, "").matchAll(/border-radius:\s*([^;}]+)/g), m => m[1].trim());
    for (const r of radii) assert.match(r, /^(?:0|2px|4px|8px|12px|50%|var\(--radius\))$/, r);
    assert.ok(radii.includes("4px") && radii.includes("8px") && radii.includes("12px"));
    const radius = css.match(/--radius: (\d+px)/);
    if (radius) assert.equal(radius[1], "12px");
  }
});

test("非法存储、读写异常各自回退到深色、跟随主题和 14", () => {
  const invalid = storage("toString"), fail = () => { throw Error("blocked"); };
  invalid.setItem("nexus:accent", "#FFFFFF");
  invalid.setItem("nexus:fontSize", "18px");
  for (const bad of [invalid, { getItem: fail }]) {
    check(settings(bad).root, "dark");
    check(chatPage("", bad).root, "dark");
  }
  const stored = storage("contrast");
  stored.setItem("nexus:accent", accents[1]);
  stored.setItem("nexus:fontSize", "18");
  const ui = settings({ getItem: stored.getItem, setItem: fail });
  for (const value of ["light", accents[2], "12"]) ui.options.find(b => b.value === value).click();
  check(ui.root, "dark");
  assert.deepEqual(ui.options.filter(b => b["aria-pressed"] === "true").map(b => b.value), ["dark", "theme", "14"]);
});

test("同源群聊原地接收五套主题、强调色和字号，load 补发最新值，拒绝其他来源", async () => {
  const ui = settings(), frame = ui.boxes.chat;
  ui.reply({ group: "main", groups: [], members: [] });
  await ui.loadChat("main");
  const src = frame.src;
  const { root, window } = chatPage(new URL(src, origin).search, storage(), null, true);
  const receive = data => window.onmessage({ origin, source: window.parent, data });
  frame.contentWindow = { postMessage(data, target) { assert.equal(target, origin); receive(data); } };
  for (const mode of Object.keys(expected)) {
    ui.choose(mode);
    check(root, mode);
  }
  ui.choose(accents[2]);
  ui.choose("18");
  check(root, "contrast", accents[2], 18);
  assert.equal(frame.src, src);
  const data = { type: "nexus-theme", theme: "cyber", accent: accents[1], fontSize: 12 };
  window.onmessage({ origin: origin + "0", source: window.parent, data });
  window.onmessage({ origin, source: {}, data });
  check(root, "contrast", accents[2], 18);
  receive({ ...data, accent: "invalid", fontSize: [18] });
  check(root, "cyber");
  frame.onload();
  check(root, "contrast", accents[2], 18);
  ui.choose("theme");
  check(root, "contrast", undefined, 18);
});

test("两页配色变量完整一致，高对比主题用更亮的浅紫焦点框，无外部资源", () => {
  assert.deepEqual(palettes(chat), colors);
  for (const [mode, values] of Object.entries(expected)) {
    const vars = colors[mode];
    assert.deepEqual(Object.keys(vars).sort(), Object.keys(colors.light).sort());
    assert.deepEqual([vars.bg, vars.accent, vars.card, vars.border], values);
  }
  assert.equal(colors.contrast.text, "#ffffff");
  assert.ok(luminance(colors.contrast.muted) >= luminance("#d0d0d0"));
  assert.equal(colors.contrast.link, "#d6ccff");
  assert.ok(luminance(colors.contrast.link) > luminance(colors.dark.link));
  for (const source of [html, chat]) {
    assert.match(source, /:root\[data-theme="contrast"\] :focus-visible \{ outline: 2px solid var\(--link\)/);
    assert.doesNotMatch(source, /https?:\/\/|(?:src|href)\s*=\s*["']?\/\/|url\(\s*["']?\/\/|@import|@font-face/i);
  }
});
