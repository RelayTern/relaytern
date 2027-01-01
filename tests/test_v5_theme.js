// node --test tests/test_v5_theme.js
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { html, page, chat, origin, storage, system, chatPage, styles, themes, palettes, luminance } = require("./v5_dom");

function settings(store, os) {
  const ui = page("#settings", store, true, os?.matchMedia);
  const options = ui.buttons(ui.boxes["settings-sections"].children[1]).filter(b => b.children[0]?.className === "theme-sample");
  assert.deepEqual(options.map(ui.text), ["浅色 Light", "深色 Dark", "午夜黑 Midnight", "赛博 Cyber", "高对比 Contrast", "跟随系统"]);
  function choose(label) { options.find((b) => ui.text(b) === label).click(); }
  function selected() { return options.filter((b) => b["aria-pressed"] === "true").map(ui.text); }
  return { ...ui, choose, selected };
}

test("中栏显示群名（不再有右栏文字按钮），左栏安全徽章可进入安全页", () => {
  const center = html.match(/<main [^>]*id="workbench">([\s\S]*?)<\/main>/)[1];
  assert.match(center, /<div class="chead">\s*<h1 id="gname"><\/h1>\s*<\/div>/);
  assert.doesNotMatch(center.split("<iframe")[0], /成员只读|位成员/);
  assert.doesNotMatch(html, /gmembers|位成员/);
  assert.match(html, /<a class="safety" href="#security" title="群聊成员只读[^"]*" id="safety-badge">安全边界 ↗<\/a>/);
  // 小徽章放在左栏底部（spacer 之后），不再是整行横幅
  const workspace = html.match(/<aside [^>]*id="workspace"[^>]*>([\s\S]*?)<\/aside>/)[1];
  assert.match(workspace, /<div class="spacer"><\/div>\s*<a class="safety"/);
  assert.match(styles(html), /\.safety \{ align-self: flex-start; display: inline-flex;[^}]*border-radius: 4px; font-size: calc\(12px/);
  const ui = page();
  assert.equal(ui.boxes.workspace.hidden, false);
  ui.boxes["safety-badge"].click();
  assert.equal(ui.location.hash, "#security");
  assert.equal(ui.boxes["security-view"].hidden, false);
  assert.equal(ui.boxes.workbench.hidden, true);
  assert.equal(ui.boxes["tab-security"]["aria-current"], "page");
});

test("默认深色，浅色选择在重绘和刷新后保持，读取异常和写入异常均回退深色", () => {
  const store = storage(), ui = settings(store, system(true));
  assert.equal(ui.root.dataset.theme, "dark");
  assert.deepEqual(ui.selected(), ["深色 Dark"]);
  ui.choose("浅色 Light");
  ui.show();
  assert.equal(ui.root.dataset.theme, "light");
  assert.equal(store.getItem("nexus:theme"), "light");
  const reload = settings(store);
  assert.equal(reload.root.dataset.theme, "light");
  assert.deepEqual(reload.selected(), ["浅色 Light"]);
  const fail = () => { throw Error("存储不可用"); };
  for (const bad of [storage("other"), { getItem: fail }]) {
    assert.equal(settings(bad).root.dataset.theme, "dark");
    assert.equal(chatPage("", bad).root.dataset.theme, "dark");
  }
  const blocked = settings({ getItem: store.getItem, setItem: fail }, system(true));
  blocked.choose("跟随系统");
  assert.equal(blocked.root.dataset.theme, "dark");
  assert.deepEqual(blocked.selected(), ["深色 Dark"]);
});

test("跟随系统保存的是选择，独立群聊共享选择，有效的 theme 参数优先", () => {
  const store = storage("light"), os = system(false), ui = settings(store, os);
  assert.equal(chatPage("", store).root.dataset.theme, "light");
  assert.equal(chatPage("?theme=dark", store).root.dataset.theme, "dark");
  ui.choose("跟随系统");
  assert.equal(store.getItem("nexus:theme"), "system");
  assert.equal(ui.root.dataset.theme, "dark");
  const standalone = chatPage("?theme=invalid", store, os), fixed = chatPage("?theme=light", store, os);
  assert.equal(standalone.window.onmessage, undefined);
  for (const light of [true, false, true]) {
    os.set(light);
    for (const { root } of [ui, standalone, settings(store, os)]) {
      assert.equal(root.dataset.theme, light ? "light" : "dark");
    }
    assert.equal(fixed.root.dataset.theme, "light");
  }
  ui.choose("深色 Dark");
  os.set(false);
  os.set(true);
  assert.equal(ui.root.dataset.theme, "dark");
});

test("iframe 打开时传递实际主题，切换时原地通知，加载完成后补发最新值", async () => {
  const os = system(true), ui = settings(storage("system"), os), frame = ui.boxes.chat;
  const sent = [];
  frame.contentWindow = { postMessage(data, target) { sent.push([{ ...data }, target]); } };
  async function open(id) {
    ui.reply({ group: id, groups: [{ id, kind: "general", name: "讨论" }], members: [] });
    await ui.loadChat(id);
    assert.equal(ui.boxes.gname.textContent, "讨论");
    const url = new URL(frame.src, origin);
    assert.equal(url.searchParams.get("group"), id);
    assert.equal(url.searchParams.get("embed"), "1");
    return url.searchParams.get("theme");
  }
  assert.equal(await open("群&一"), "light");
  const src = frame.src;
  os.set(false);
  frame.onload();
  ui.choose("浅色 Light");
  ui.choose("深色 Dark");
  assert.equal(frame.src, src);
  assert.deepEqual(sent, ["dark", "dark", "light", "dark"].map(theme => [{ type: "nexus-theme", theme, accent: "theme", fontSize: 14, wide: false, visible: false }, origin]));  // 在设置页里，群聊看不见
  assert.equal(await open("二"), "dark");
});

test("只接受同源父窗口发来的 nexus-theme 有效主题消息", () => {
  const { window, root } = chatPage("?embed=1&theme=dark", storage("light"), null, true);
  const good = { origin, source: window.parent, data: { type: "nexus-theme", theme: "light" } };
  for (const bad of [{ origin: origin + "0" }, { source: {} }, { source: null }, { data: null },
    { data: { type: "other", theme: "light" } }, ...["system", "LIGHT", "", 1, ["light"]].map(theme =>
      ({ data: { type: "nexus-theme", theme } }))]) {
    window.onmessage({ ...good, ...bad });
    assert.equal(root.dataset.theme, "dark");
  }
  window.onmessage(good);
  assert.equal(root.dataset.theme, "light");
  window.onmessage({ ...good, data: { type: "nexus-theme", theme: "dark" } });
  assert.equal(root.dataset.theme, "dark");
});

test("两页使用相同的五套 V6 主题，正文、次要文字、按钮、状态文字和背景的对比度至少 4.5:1", () => {
  const colors = palettes(html);
  assert.deepEqual(palettes(chat), colors);
  assert.deepEqual(Object.keys(colors).sort(), ["contrast", "cyber", "dark", "light", "midnight"]);
  // 抽查设计稿 docs/design/v6-final.md「配色」的取值：主区、两侧栏、面板、按钮底、正文、次要文字
  const keys = ["bg", "sidebar", "card", "card-alt", "text", "muted"];
  assert.deepEqual(keys.map(k => colors.dark[k]), ["#1a1c20", "#141518", "#1a1c20", "#25282d", "#e2e5e9", "#a8aeb8"]);
  assert.deepEqual(keys.map(k => colors.light[k]), ["#ffffff", "#f2f3f5", "#ffffff", "#e8eaed", "#23272e", "#545b66"]);
  assert.deepEqual(keys.map(k => colors.cyber[k]), ["#0f172b", "#0a1020", "#0f172b", "#1a2440", "#e3e8f5", "#a2adca"]);
  // 状态色统一为运行、通过、警告、失败四种（空闲用次要文字的灰），两种基础主题的取值来自设计稿
  const status = ["run", "success", "warning", "danger"];
  assert.deepEqual(status.map(k => colors.dark[k]), ["#7fbcff", "#6fd69a", "#efc062", "#ff9a96"]);
  assert.deepEqual(status.map(k => colors.light[k]), ["#175ab5", "#176a40", "#7a4d00", "#ab1e27"]);
  for (const [mode, vars] of Object.entries(colors)) {
    assert.equal(vars.accent, "#6a4bdc", mode);  // 主色取自标志的紫色，五套主题相同
    // 三家标识色：梅红、青绿、橄榄，各主题相同，上面是白字
    assert.deepEqual(["claude", "codex", "agy"].map(a => [vars[a + "-bg"], vars[a + "-fg"]]),
      [["#a63f6d", "#ffffff"], ["#0f7078", "#ffffff"], ["#5c691d", "#ffffff"]], mode);
    assert.equal(vars["bubble-me"], "var(--card-alt)");  // 自己的消息是比背景高一级的灰，不再是大片主色
    assert.equal(vars["bubble-other"], "var(--card)");
    function check(fg, bg, least = 4.5) {
      const a = luminance(vars[fg]), b = luminance(vars[bg]);
      const ratio = (Math.max(a, b) + .05) / (Math.min(a, b) + .05);
      assert.ok(ratio >= least, [mode, fg, bg, ratio.toFixed(2)].join(" "));
    }
    // 文字和状态色在所有底色上：页面、侧栏、面板、按钮、输入框和代码、选中行
    for (const bg of ["bg", "sidebar", "card", "card-alt", "code-bg", "selected"]) {
      for (const fg of ["text", "muted", "label", "heading", "link", ...status]) check(fg, bg);
    }
    // 状态色和正文在四种淡底色上（提示条、状态标签、差异行）
    for (const s of status) { check(s, s + "-bg"); check("text", s + "-bg"); check("muted", s + "-bg"); }
    // 标志（T-148）：浅色主题用设计文件里的颜色，深色的四套换成浅紫和浅橙；在顶栏和页面底色上都不低于 3:1
    assert.deepEqual([vars["logo-bird"], vars["logo-beak"]], mode === "light" ? ["#6a4bdc", "#ef7d3b"] : ["#c3b5ff", "#ff9d62"], mode);
    for (const bg of ["bg", "sidebar"]) check("logo-bird", bg, 3);
    check("heading", "border");  // 按钮悬停：底色提高一级（分隔线色），文字变亮
    check("on-accent", "accent");
    check("on-accent", "accent-hover");
    for (const agent of ["codex", "claude", "agy"]) check(agent + "-fg", agent + "-bg");
    assert.equal(vars["danger-solid"], undefined);  // 危险操作改为描边红字，不再有实心红按钮
  }
  const css = styles(chat);
  assert.match(css, /\.bubble \{[^}]*background: var\(--bubble-other\); color: var\(--text\)/);
  assert.match(css, /\.msg\.me \.bubble \{[^}]*background: var\(--bubble-me\); color: var\(--text\)/);
  assert.match(css, /\.btime \{[^}]*color: var\(--muted\)/);
  assert.doesNotMatch(css, /\.msg\.me[^{]*\{[^}]*var\(--on-accent\)/);
  assert.match(css, /\.mbody pre \{[^}]*background: var\(--code-bg\); color: var\(--text\)/);
  assert.match(css, /button\.danger \{[^}]*background: transparent; color: var\(--danger\)/);
  assert.match(styles(html), /\.btn\.danger \{ color: var\(--danger\); background: transparent;/);
});

test("群聊里三家成员的颜色以页面标识色为准（不看 chat.toml 的 color），其他成员仍用配置色", () => {
  const vm = require("node:vm");
  const source = chat.match(/^const FACE = .*$/m)[0] + "\n" + chat.match(/^function tint\(e, m\) \{[\s\S]*?\n\}/m)[0] + "\n({ tint })";
  const { tint } = vm.runInNewContext(source);
  const box = () => ({ style: { setProperty(k, v) { this[k] = v; } } });
  const color = m => tint(box(), m).style["--c"];
  assert.equal(color({ command: ["claude", "-p"], color: "#d97757" }), "var(--claude-bg)");
  assert.equal(color({ command: ["codex", "exec"], color: "#10a37f" }), "var(--codex-bg)");
  assert.equal(color({ command: ["agy"], color: "#4285f4" }), "var(--agy-bg)");
  assert.equal(color({ command: ["other"], color: "#123456" }), "#123456");
  assert.equal(color({ name: "所有人", color: "" }), undefined);
  assert.equal(chat.match(/tint\(/g).length, 5);  // 定义 + 四处调用，调用都传成员本身
  assert.doesNotMatch(chat, /tint\([^;]*m\.color\)/);
});

test("页面样式与脚本中的颜色集中在主题变量里", () => {
  for (const source of [html, chat]) {
    assert.match(source, /<html [^>]*data-theme="dark"/);
    // 例外限于标签图标（标志的颜色也是主题变量）、强调色的黑白前景和 Agent 头像图案（含字母头像色表）。
    // 接力线的线色是工作台独有的变量，和主题变量写在一起（对比度在 test_v5_relay.js 里检查）。
    const rest = source.replace(themes, "").replace(/^  html(?:\[data-theme="\w+"\])? \{(?: --l-\w+: #[\da-f]{6};)+ \}$/gm, "")
      .replace('? "#000000" : "#ffffff"', "")
      .replace(/<link rel="icon"[^>]*>/g, "")
      .replace(/^const FACE = .*$/m, "");
    assert.doesNotMatch(rest, /#(?:[\da-f]{3,4}|[\da-f]{6}|[\da-f]{8})\b|(?:rgb|hsl)a?\(/i);
  }
});
