// node --test tests/test_v5_wide.js
// 宽屏布局（T-081、T-085）：这里没有浏览器，按 CSS 里的数字计算各列宽度
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { html, chat, page, chatPage, origin, storage, system, styles, mediaBlocks } = require("./v5_dom");

const QUERY = "@media (min-width: 1920px)";
const css = styles(html).replace(/\/\*[\s\S]*?\*\//g, ""), blocks = mediaBlocks(css, QUERY), wide = blocks[0];
const base = css.replace(wide, "");  // 去掉宽屏规则后剩下的，就是 1920px 以下生效的样式
const chatCss = styles(chat).replace(/\/\*[\s\S]*?\*\//g, "");
const tick = () => new Promise((resolve) => setImmediate(resolve));

function rule(source, selector) {  // 取出选择器完全相同的一条规则
  const found = [...source.matchAll(/([^{}]+)\{([^{}]*)\}/g)].find((m) => m[1].trim() === selector);
  assert.ok(found, selector);
  return found[2];
}

test("宽屏规则只有一个断点 1920px，各项宽度按规格", () => {
  assert.equal(blocks.length, 1);
  assert.deepEqual([...css.matchAll(/@media[^{]*19\d\d[^{]*/g)].map((m) => m[0].trim()), [QUERY]);
  assert.match(rule(wide, ".app"), /^ --lw: 264px; --rw: 420px; $/);
  // 各页铺满主区：去掉最大宽度，左右内边距 40px
  assert.match(rule(wide, "#git-view, #security-view, #projects-view, #settings-sections"), /^ padding-left: 40px; padding-right: 40px; $/);
  assert.match(rule(wide, "#projects-panel, #security-panel, #security-search-row, #settings-sections > .blk"), /^ max-width: none; $/);
  assert.match(rule(wide, "#git-layout.overview"), /^ grid-template-columns: minmax\(0, 1fr\) 480px; max-width: none; $/);
  assert.deepEqual([...wide.matchAll(/max-width: ([^;]+);/g)].map((m) => m[1]), ["none", "none"]);
  assert.match(rule(wide, ".sec-defense, #projects-panel > section"), /display: grid; grid-template-columns: repeat\(2, minmax\(0, 1fr\)\);/);
  assert.match(rule(wide, ".sec-side"), /margin-top: 0;/);
  // 媒体查询不增加优先级：宽屏规则要写在同名的普通规则后面才生效
  for (const own of [".app { --lw: 220px", "#git-layout.overview {", "#projects-panel, #security-panel, #security-search-row {", "#settings-sections > .blk {", ".sec-side {", ".hub-row {",
    "#git-view {", "#security-view {", "#projects-view {", "#settings-sections {"])
    assert.ok(css.indexOf(own) >= 0 && css.indexOf(own) < css.indexOf(QUERY), own);
});

test("1920px 以下的规则没有变", () => {
  assert.match(rule(base, ".app"), /--lw: 220px; --rw: 340px;.*grid-template-columns: var\(--lw\) minmax\(520px, 1fr\) var\(--rw\);/);
  assert.match(rule(base, "#git-layout.overview"), /grid-template-columns: minmax\(0, 1fr\) 320px;.*max-width: 1480px;/);
  assert.match(rule(base, "#projects-panel, #security-panel, #security-search-row"), /max-width: 960px;/);
  assert.match(rule(base, "#settings-sections > .blk"), /max-width: 960px;/);
  for (const view of ["#git-view", "#security-view", "#projects-view", "#settings-sections"]) assert.match(rule(base, view), /padding: 24px 32px 48px;/, view);
  assert.doesNotMatch(base, /\.glist li:hover|\.git-commit:hover/);
  assert.match(rule(base, ".hub-row"), /grid-template-columns: minmax\(144px, 18%\) minmax\(0, 1fr\) auto auto;/);
  assert.doesNotMatch(base, /#projects-panel > section|\.sec-defense[^{]*\{[^}]*grid/);  // 单列
  // 防线状态多包了一层，上下间距仍和相邻的 .blk 一样
  assert.equal(rule(base, ".sec-side").trim(), rule(base, ".blk + .blk").trim());
  assert.match(rule(base, "#security-panel > .sec-defense"), /margin: 0;/);
});

test("宽屏下左右栏仍能收起，把手跟着列宽走，中栏不小于最小宽度", () => {
  // 收起规则多一个类名，优先级高于宽屏的 .app；宽屏里不再写收起和把手的规则
  assert.doesNotMatch(wide, /collapsed|pane-|minmax\(520px/);
  const panes = mediaBlocks(css, "@media (min-width: 1200px)").join("\n");
  assert.match(panes, /\.app\.left-collapsed \{ --lw: 0px; \}\s*\.app\.right-collapsed \{ --rw: 0px; \}/);
  assert.match(rule(panes, "#left-edge"), /var\(--lw\)/);
  assert.match(rule(panes, "#right-edge"), /var\(--rw\)/);
  const [left, right] = rule(wide, ".app").match(/\d+/g).map(Number);
  assert.ok(1920 - left - right >= 520);
  // 四档字号只改 --fs-scale：宽屏规则不写字号
  assert.doesNotMatch(wide, /font|--fs-scale/);
});

test("Git 的提交行鼠标移上去时整行浅底高亮，不改变排版", () => {
  const hover = rule(wide, ".glist li:hover, .git-commit:hover");
  assert.match(hover, /background: var\(--card-alt\);/);
  assert.doesNotMatch(hover, /padding|margin|border|width/);
});

test("四档字号下都没有横向滚动条：左右栏拖到最宽时，各页的固定列仍放得下，其余的列可以缩到 0", () => {
  const { left, right } = JSON.parse(page().run("JSON.stringify(PANE_SIZE)"));
  const main = 1920 - left.max - 2 * 40;  // Git、安全、项目、设置页没有右栏
  const px = (text, scale) => [...text.matchAll(/calc\((\d+)px \* var\(--fs-scale\)\)|(\d+)px/g)].reduce((sum, m) => sum + (m[1] ? m[1] * scale : Number(m[2])), 0);
  const columns = (source, selector) => rule(source, selector).match(/grid-template-columns: ([^;]+);/)[1];
  const half = (main - 40) / 2;
  for (const size of [12, 14, 16, 18]) {
    const scale = size / 14, git = main - 480 - 40;
    for (const [name, room, source, selector, gaps] of [
      ["提交行", git, base, ".glist li", 24 + 3 * 16], ["安全事件", main, base, ".sec-events .sec-line", 3 * 12],
      ["设置行", main - 240, base, ".setting-row", 2 * 24], ["项目行", half, base, ".hub-row", 3 * 16]]) {
      const list = columns(source, selector);
      assert.match(list, /minmax\(0, 1fr\)/, name);
      assert.ok(px(list.replace("minmax(0, 1fr)", ""), scale) + gaps < room - 200 * scale, `${name} ${size}`);  // 给 1fr 的文字和 auto 的按钮至少留 200px
    }
  }
  assert.ok(1920 - left.max - right.max >= 520);
  for (const list of [columns(wide, "#git-layout.overview"), columns(wide, ".sec-defense, #projects-panel > section")]) assert.match(list, /minmax\(0, 1fr\)/);
  assert.doesNotMatch(wide, /min-width: \d|100vw|nowrap/);
  // 群聊：列宽不超过容器减去两侧留白；正文的 1200px 只是上限；代码块和表格在自己的框里滚动
  const rules = [...chatCss.matchAll(/html\[data-wide="on"\][^{}]*\{([^{}]*)\}/g)].map((m) => m[1]).join("\n");
  assert.doesNotMatch(rules, /min-width|(?<!max-)width: (?!calc\(100% - 40px\))|nowrap|font/);
  assert.match(rule(chatCss, ".tablewrap"), /max-width: 100%; overflow-x: auto;/);
  assert.match(rule(chatCss, ".mbody pre"), /overflow-x: auto;/);
});

const ON = 'html[data-wide="on"] ';  // chat.html 的宽屏规则都以它开头
const sidePad = (selector) => Number(rule(chatCss, selector).match(/padding: \d+(?:px)? (\d+)px/)[1]);

test("宽屏时群聊的标题行、消息和输入框用同一个宽度变量，左右对齐，不用屏幕宽度的媒体查询放宽", () => {
  assert.deepEqual([...chatCss.matchAll(/--chat-w: ([^;]+);/g)].map((m) => m[1]), ["clamp(1200px, 82vw, 1680px)"]);
  assert.match(rule(chatCss, ON.trim()), /--chat-w: clamp/);
  const column = rule(chatCss, ON + ":is(.chat-head, .notice, .comp-wrap)"), item = rule(chatCss, ON + "#log > *"), log = rule(chatCss, ON + "#log");
  assert.match(column, /max-width: var\(--chat-w\); margin-left: auto; margin-right: auto;/);
  assert.match(item, /max-width: calc\(var\(--chat-w\) \+ 16px\);/);
  assert.match(log, /scrollbar-gutter: stable both-edges;/);  // 滚动条只占一侧时，消息会偏离正中
  assert.match(rule(chatCss, ON + ".chat-head"), /padding: 4px 0 8px;/);
  assert.doesNotMatch(chatCss, /@media[^{]*min-width/);
  // #log 的宽屏规则和 body.embed #log 优先级相同，要写在后面才生效
  assert.ok(chatCss.indexOf(ON + "#log {") > chatCss.indexOf("body.embed #log {"));

  const inset = Number(column.match(/width: calc\(100% - (\d+)px\)/)[1]);
  const logPad = sidePad(ON + "#log"), msgPad = Number(rule(chatCss, ".msg").match(/padding: (\d+)px;/)[1]);
  const bar = Number(chatCss.match(/::-webkit-scrollbar \{ width: (\d+)px/)[1]);
  function box(viewport, center) {  // viewport：群聊页自己的宽度，vw 按它算；center：消息区所在那一栏去掉内边距后的宽度
    const chatW = Math.max(1200, Math.min(.82 * viewport, 1680)), width = Math.min(center - inset, chatW);
    const message = Math.min(center - 2 * logPad - 2 * bar, chatW + 2 * msgPad) - 2 * msgPad;
    assert.ok(Math.abs(message - width) < .01, `${viewport}`);  // 都居中，宽度相等就左右对齐
    return Math.round(width);
  }
  const embedded = (screen, left, right) => {  // 工作台中栏左右内边距共 20px；收起的一侧给把手留 28px
    const frame = screen - (left || 28) - (right || 28) - 20;
    return box(frame, frame - 2 * sidePad("body.embed .col-center"));
  };
  const alone = (screen) => box(screen, screen - 250 - 320 - 2 * sidePad(".col-center"));
  assert.equal(embedded(1920, 264, 420), 1164);
  // 2560px：默认、收起右栏、两栏都收起、左栏拖窄、两栏拖到最宽，列宽跟着 iframe 变
  assert.deepEqual([[264, 420], [264, 0], [0, 0], [180, 420], [400, 640]].map(([l, r]) => embedded(2560, l, r)), [1522, 1680, 1680, 1591, 1230]);
  assert.deepEqual([1920, 2560].map(alone), [1270, 1680]);
});

test("宽屏时单条消息的文字最宽 1200px，代码块、表格和图片可以用满整列", () => {
  const text = ON + ".mbody :is(p, h1, h2, h3, h4, h5, h6)";
  assert.match(rule(chatCss, text), /^ max-width: 1200px; $/);
  const wideRules = [...chatCss.matchAll(/(html\[data-wide="on"\][^{}]*)\{/g)].map((m) => m[1].trim());
  assert.ok(wideRules.every((s) => !/\.bubble|\.mcol|\.thumbs|img|pre|table|\bul\b|\bol\b|\bli\b|blockquote/.test(s)), wideRules.join("\n"));
  for (const selector of [".bubble", ".tablewrap", ".thumbs"]) assert.match(rule(chatCss, selector), /max-width: 100%;/, selector);
  assert.doesNotMatch(rule(chatCss, ".mbody pre"), /max-width/);
  // 列表项和引用里的文字也包在 p 里，才能只限制文字、不限制它们里面的代码块
  assert.match(chat, /el\("li", null, blocks\(it\.lines, depth \+ 1\)\)/);
  assert.match(chat, /el\("blockquote", null, blocks\(quoted, depth \+ 1\)\)/);
  assert.match(chat, /out\.push\(el\("p", null, inline\(para/);
  // 系统消息：整条仍和列等宽，右内边距留出 1200px 以外的部分
  const [, , , left] = rule(chatCss, ".msg.system").match(/padding: (\d+)px (\d+)px \d+px (\d+)px/).map(Number);
  const [, cut] = rule(chatCss, ON + ".msg.system").match(/^ padding-right: max\(8px, calc\(min\(100%, var\(--chat-w\) \+ 16px\) - (\d+)px\)\); $/).map(Number);
  assert.equal(cut - left, 1200);
});

test("1920px 以下群聊的规则没有变：嵌入页和独立页都是原来的宽度和留白", () => {
  const narrow = chatCss.replace(/html\[data-wide="on"\][^{}]*\{[^{}]*\}/g, "");  // 去掉宽屏规则后剩下的
  assert.doesNotMatch(narrow, /data-wide|--chat-w|scrollbar-gutter/);
  assert.match(rule(narrow, ".col-center"), /padding: 12px 20px;/);
  assert.match(rule(narrow, ".chat-head"), /padding: 4px 8px 8px;/);
  assert.doesNotMatch(rule(narrow, ".chat-head") + rule(narrow, ".notice"), /width|margin-(left|right)|margin:/);  // 占满中栏
  assert.match(rule(narrow, "#log"), /padding: 16px 16px 24px;/);
  assert.match(rule(narrow, "#log > *"), /width: 100%; max-width: 832px; align-self: center;/);
  assert.match(rule(narrow, ".comp-wrap"), /width: 100%; max-width: 816px; margin: 0 auto;/);
  assert.match(rule(narrow, "body.embed .col-center"), /padding: 0 6px 8px;/);
  assert.match(rule(narrow, "body.embed #log"), /padding: 16px 4px 24px;/);
  assert.match(rule(narrow, "main.shell"), /grid-template-columns: 250px minmax\(0, 1fr\) 320px;/);

  const box = (screen, sides, pad) => Math.min(screen - sides - pad, 816);
  const embedded = 20 + 2 * sidePad("body.embed .col-center"), alone = 2 * sidePad(".col-center");
  assert.deepEqual([1280, 1440, 1919].map((w) => box(w, 220 + 340, embedded)), [688, 816, 816]);
  assert.deepEqual([1280, 1440, 1919].map((w) => box(w, 250 + 320, alone)), [670, 816, 816]);
});

test("群聊是不是宽屏：独立页看自己的窗口，嵌入页只听 V5 的，跨过 1920px 时原地切换", async () => {
  const os = system(false, false), own = chatPage("?group=main", storage(), os);
  assert.equal(own.root.dataset.wide, "off");
  os.setWide(true);
  assert.equal(own.root.dataset.wide, "on");
  assert.equal(chatPage("", storage(), os).root.dataset.wide, "on");
  assert.equal(chatPage("", storage()).root.dataset.wide, "off");  // 没有 matchMedia 时按窄屏

  const ui = page("", storage(), true, os.matchMedia), frame = ui.boxes.chat;
  os.setWide(false);  // 群聊还没打开时跨过断点，不发消息
  const open = async (id) => {
    ui.reply({ group: id, groups: [], members: [] });
    await ui.loadChat(id);
    return new URL(frame.src, origin).search;
  };
  assert.doesNotMatch(await open("a"), /wide/);
  os.setWide(true);
  const search = await open("b"), src = frame.src;
  assert.match(search, /&wide=1$/);
  const { root, window } = chatPage(search, storage(), system(false, false), true);  // iframe 自己的宽度不够 1920px
  assert.equal(root.dataset.wide, "on");
  const send = (data, from = {}) => window.onmessage({ origin, source: window.parent, data, ...from });
  frame.contentWindow = { postMessage: (data) => send(data) };
  for (const wide of [false, true, false]) {
    os.setWide(wide);
    assert.equal(root.dataset.wide, wide ? "on" : "off");
  }
  assert.equal(frame.src, src);  // 不重新加载，输入框里的字还在
  const data = { type: "nexus-theme", theme: "dark", wide: true };
  send(data, { source: {} });
  send(data, { origin: origin + "0" });
  send({ ...data, wide: "1" });
  assert.equal(root.dataset.wide, "off");
  os.matchMedia("(min-width: 1920px)").matches = true;  // 加载期间错过了消息，加载完成后补发
  frame.onload();
  assert.equal(root.dataset.wide, "on");
});

test("防线状态左边是受保护路径，右边是 hook_guard 和固定规则；读取问题在两列上面", async () => {
  const ui = page(), panel = ui.boxes["security-panel"];
  ui.reply({ protected: [{ path: "AGENTS.md", source: "写死", state: "未改动" }], hook_guard: "已配置", events: [], problems: ["读不到"] });
  ui.reply({ text: "- T-001：一", truncated: false, dirty: false, problems: [] });
  ui.navigate("#security");
  await tick();
  const [problems, columns, ...rest] = Array.from(panel.children);
  assert.equal(ui.text(problems), "· 读不到");
  assert.equal(columns.className, "sec-defense");
  assert.equal(rest.length, 0);
  const [left, right, ...more] = Array.from(columns.children);
  assert.equal(left["aria-label"], "受保护路径");
  assert.equal(right.className, "sec-side");
  assert.deepEqual(Array.from(right.children, (s) => s["aria-label"]), ["hook_guard", "固定规则"]);
  assert.equal(more.length, 0);
  for (const hash of ["#security/confirmed", "#security/events"]) {  // 另外两个页签没有这一层，单列铺满
    ui.navigate(hash);
    assert.ok(Array.from(panel.children).every((n) => n.className !== "sec-defense"), hash);
  }
});

test("项目排成两列：只有一个项目，或带接入命令、失败原因、日志时都不溢出", async () => {
  const long = "x".repeat(300);
  const projects = [
    { name: "stopped", path: "F:\\" + long, status: "stopped", label: "已停止", reason: long, log: [long] },
    { name: "fresh", path: "F:\\fresh", status: "unattached", label: "未接入", reason: "", attach: "python " + long },
  ];
  for (const list of [[], projects.slice(0, 1), projects]) {
    const ui = page(), panel = ui.boxes["projects-panel"];
    ui.reply({ hub: { name: "cgm", path: "F:\\CGM" }, error: "", projects: list });
    ui.navigate("#projects");
    await tick();
    const [section, ...notes] = Array.from(panel.children);
    assert.equal(section.tagName, "SECTION");  // 两列的容器里只有项目，提示文字在外面占整行
    assert.deepEqual(Array.from(section.children, (n) => n.className), Array(list.length + 1).fill("hub-row"));
    assert.ok(notes.every((n) => n.className !== "hub-row"));
    if (!list.length) continue;
    const more = Array.from(section.children[1].children).find((n) => n.className === "hub-more");
    more.children[0].click();
    const row = panel.children[0].children[1];  // 点开日志后整页重画
    assert.equal(ui.text(row).split(long).length - 1, 3);  // 路径、原因和展开的日志都在这个项目自己的一格里
  }
  // 列宽下限是 0，长内容在格内换行；第二行起的说明、命令和日志占满自己那一格
  assert.match(rule(wide, ".sec-defense, #projects-panel > section"), /repeat\(2, minmax\(0, 1fr\)\)/);
  assert.match(rule(base, "#projects-view"), /overflow-wrap: anywhere;/);
  assert.match(rule(base, ".hub-row pre"), /white-space: pre-wrap; overflow-wrap: anywhere;/);
  assert.match(rule(base, ".hub-row .hub-auto, .hub-row .reason, .hub-row .hub-more"), /grid-column: 1 \/ -1;/);
  assert.match(rule(wide, ".hub-row"), /align-content: start;/);  // 旁边一格更高时，这一格的内容不被拉开
});
