// node --test tests/test_v5_panes.js
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { html, page, styles, mediaBlocks } = require("./v5_dom");

function storage() {
  const data = new Map();
  return { data, getItem: (key) => data.get(key) ?? null, setItem: (key, value) => data.set(key, value) };
}

function handles(b) {
  return ["left", "right"].map(side => {
    const h = b[side + "-handle"];
    return { expanded: h["aria-expanded"], label: h["aria-label"], title: h.title, arrow: h["data-arrow"],
      controls: h["aria-controls"], shown: !b[side + "-edge"].hidden };
  });
}

test("页面里不再有收起/展开右栏的文字按钮，把手是带图标的真按钮", () => {
  assert.doesNotMatch(html, />\s*(收起|展开)[左右]栏\s*</);
  assert.doesNotMatch(html, /right-toggle/);
  assert.doesNotMatch(html, /textContent = [^;\n]*[左右]栏/);
  const app = html.match(/<div class="app" id="app">([\s\S]*?)\n<\/div>/)[1];
  for (const [side, label, arrow] of [["left", "收起左栏", "left"], ["right", "收起右栏", "right"]]) {
    const edge = app.match(new RegExp(`<div class="pane-edge" id="${side}-edge"><div class="pane-bar"[^>]*></div><button ([^>]*)>(<svg[\\s\\S]*?</svg>)</button></div>`));
    assert.ok(edge, side);
    const [, attrs, icon] = edge;
    assert.match(attrs, new RegExp(`class="pane-handle" id="${side}-handle" type="button"`));
    assert.match(attrs, /aria-controls="\w+"/);
    assert.match(attrs, /aria-expanded="true"/);
    assert.match(attrs, new RegExp(`aria-label="${label}" title="${label}" data-arrow="${arrow}"`));
    assert.doesNotMatch(attrs, /tabindex|disabled/);  // 按钮本身可聚焦，回车和空格由浏览器触发 click
    assert.match(icon, /aria-hidden="true"/);
  }
  const css = styles(html);
  const wide = mediaBlocks(css, "@media (min-width: 1200px)").join("\n");
  assert.match(wide, /\.pane-handle \{[^}]*width: 20px; height: 20px;[^}]*border-radius: 50%;/);
  assert.match(wide, /\.pane-handle \{[^}]*top: 50%;[^}]*margin-top: -10px;/);  // 垂直居中
  assert.match(wide, /\.pane-edge:hover::before, \.pane-edge:focus-within::before \{ background: var\(--link\); \}/);
  assert.match(wide, /\.pane-edge:hover \.pane-handle, \.pane-handle:focus-visible \{ border-color: var\(--link\);/);
  assert.match(wide, /\.pane-handle\[data-arrow="right"\] svg \{ transform: scaleX\(-1\); \}/);
  assert.match(css, /(^|\n)\s*:focus-visible \{ outline: 2px solid var\(--link\)/);  // 焦点框沿用全局样式
  // 把手和悬停条只用主题变量着色，五种主题都跟着换色
  for (const rule of wide.match(/\.pane-[^{]*\{[^}]*\}/g)) assert.doesNotMatch(rule, /#[0-9a-f]{3,6}\b|rgba?\(/i, rule);
});

test("两个把手分别收起和展开左右栏，箭头、文字和 aria-expanded 跟随状态", () => {
  const store = storage(), { boxes: b } = page("", store);
  assert.deepEqual(handles(b), [
    { expanded: "true", label: "收起左栏", title: "收起左栏", arrow: "left", controls: "workspace", shown: true },
    { expanded: "true", label: "收起右栏", title: "收起右栏", arrow: "right", controls: "execution", shown: true }]);
  assert.doesNotMatch(b.app.className, /collapsed|animate/);
  b["left-handle"].click();
  assert.match(b.app.className, /\bleft-collapsed\b/);
  assert.doesNotMatch(b.app.className, /right-collapsed/);
  assert.match(b.app.className, /\banimate\b/);
  assert.deepEqual(handles(b)[0], { expanded: "false", label: "展开左栏", title: "展开左栏", arrow: "right", controls: "workspace", shown: true });
  b["right-handle"].click();
  assert.match(b.app.className, /\bright-collapsed\b/);
  assert.deepEqual(handles(b)[1], { expanded: "false", label: "展开右栏", title: "展开右栏", arrow: "left", controls: "execution", shown: true });
  // 收起只靠 CSS 类：单列布局里两栏照常显示，所以不改 hidden
  assert.ok(!b.workspace.hidden && !b.execution.hidden);
  assert.deepEqual([...store.data].filter(([k]) => /^nexus:v5:(left|right)$/.test(k)), [["nexus:v5:left", "closed"], ["nexus:v5:right", "closed"]]);
  b["left-handle"].click();
  b["right-handle"].click();
  assert.doesNotMatch(b.app.className, /collapsed/);
  assert.deepEqual(handles(b).map(h => [h.expanded, h.label, h.arrow]), [["true", "收起左栏", "left"], ["true", "收起右栏", "right"]]);
  assert.equal(store.data.get("nexus:v5:left"), "open");
});

test("刷新后保持；左栏收起在工作台、任务、Git、安全页都生效，右栏把手只在工作台", async () => {  // 设置页的左栏另记，见 test_v5_details.js
  const store = storage(), ui = page("#tasks", store), b = ui.boxes;
  assert.ok(!b["left-edge"].hidden && b["right-edge"].hidden);
  assert.equal(b["left-handle"]["aria-controls"], "task-sidebar");
  b["left-handle"].click();
  ui.navigate("#");
  assert.match(b.app.className, /\bleft-collapsed\b/);
  assert.deepEqual(handles(b).map(h => [h.expanded, h.controls, h.shown]), [["false", "workspace", true], ["true", "execution", true]]);
  b["right-handle"].click();
  for (const [hash, sidebar] of [["", "workspace"], ["#tasks", "task-sidebar"], ["#git", "git-sidebar"], ["#security", "security-sidebar"], ["#projects", "workspace"]]) {
    const reload = page(hash, store), r = reload.boxes;
    assert.match(r.app.className, /\bleft-collapsed\b/, hash);
    assert.match(r.app.className, /\bright-collapsed\b/, hash);
    assert.doesNotMatch(r.app.className, /animate/, hash);  // 打开页面时不播放过渡
    assert.ok(!r[sidebar].hidden, hash);
    assert.deepEqual(handles(r)[0], { expanded: "false", label: "展开左栏", title: "展开左栏", arrow: "right", controls: sidebar, shown: true }, hash);
    assert.equal(r["right-edge"].hidden, hash !== "", hash);
    if (!hash) assert.deepEqual(handles(r)[1].label, "展开右栏");
  }
  const review = page("", store);  // 审查页没有左栏，也不显示左把手
  review.reply({ key: "T-007", title: "审查", implementers: "codex", reviewer: "claude", summary: "说明", message: "feat: 审查",
    problems: [], version: "abc", files: [{ path: "a.txt", status: "修改", added: 1, removed: 0 }] });
  review.reply({ lines: [{ kind: "add", old: null, new: 1, text: "x" }] });
  review.navigate("#review/T-007");
  await new Promise(resolve => setImmediate(resolve));
  assert.ok(!review.boxes["review-view"].hidden);
  assert.ok(review.boxes["left-edge"].hidden && review.boxes["right-edge"].hidden);
});

test("存储读取或写入失败时默认展开，仍能切换", () => {
  const fail = () => { throw Error("禁止存储"); };
  for (const store of [undefined, { getItem: fail, setItem: fail }, { getItem: () => "bad", setItem() {} }]) {
    const { boxes: b } = page("", store);
    assert.deepEqual(handles(b).map(h => h.expanded), ["true", "true"]);
    b["right-handle"].click();
    assert.equal(b["right-handle"]["aria-expanded"], "false");
    assert.match(b.app.className, /\bright-collapsed\b/);
  }
});

test("收起规则和把手只在 1200px 以上生效，约 150ms 过渡，减少动态效果时不做动画", () => {
  const css = styles(html), wide = mediaBlocks(css, "@media (min-width: 1200px)");
  assert.equal(wide.filter(block => block.includes("-collapsed")).length, 1);
  const outside = wide.reduce((rest, block) => rest.replace(block, ""), css);
  assert.doesNotMatch(outside, /-collapsed|\.pane-handle|\.pane-edge:not/);
  assert.match(outside, /\.pane-edge \{ display: none; \}/);  // 1200px 以下（单列布局）不显示把手
  const block = wide.find(b => b.includes("-collapsed"));
  assert.match(block, /\.app\.left-collapsed \{ --lw: 0px; \}/);
  assert.match(block, /\.app\.right-collapsed \{ --rw: 0px; \}/);
  assert.match(block, /\.pane-edge:not\(\[hidden\]\) \{ display: block; position: absolute;/);
  assert.match(block, /#left-edge \{ left: max\(4px, calc\(var\(--lw\) - 1px\)\); \}/);   // 收起后贴页面左边缘
  assert.match(block, /#right-edge \{ right: max\(4px, calc\(var\(--rw\) - 10px\)\); \}/);  // 收起后贴页面右边缘
  assert.match(block, /\.app\.left-collapsed > aside\.left, \.app\.right-collapsed > section\.right \{ visibility: hidden;/);
  assert.match(block, /\.app\.animate \{ transition: grid-template-columns \.15s ease; \}/);
  assert.match(block, /\.app\.animate > main, \.app\.animate > \.pane-edge \{ transition: margin \.15s ease, left \.15s ease, right \.15s ease; \}/);
  assert.match(block, /\.app\.animate\.left-collapsed > aside\.left, \.app\.animate\.right-collapsed > section\.right \{ transition: visibility 0s linear \.15s; \}/);
  const [reduced] = mediaBlocks(css, "@media (prefers-reduced-motion: reduce)");
  assert.match(reduced, /\.app, \.app > \* \{ transition: none !important; \}/);
});
