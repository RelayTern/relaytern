// node --test tests/test_v5_chat_fold.js
// T-076：群聊的长消息折叠、展开、收起后停在消息开头、搜索命中自动展开；群聊标题行和连续发言计数。
// 折叠函数直接取自 chat.html；这里只模拟排版结果（每行文字的位置）和滚动位置。
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const vm = require("node:vm");
const { html, chat, chatTr, styles } = require("./v5_dom");

const script = chat.slice(chat.indexOf("<script>") + 8, chat.indexOf("</script>", chat.indexOf("<script>")));
const fn = (name) => {
  const m = script.match(new RegExp(`^function ${name}\\([\\s\\S]*?\\n\\}`, "m"));
  assert.ok(m, name);
  return m[0];
};
const LINE = 20, LIMITS = script.match(/^const FOLD_LINES = .*$/m)[0];

function element(props = {}) {
  const classes = new Set();
  return { style: {}, dataset: {}, hidden: false, textContent: "", setAttribute(k, v) { this[k] = v; },
    classList: { contains: (c) => classes.has(c), toggle: (c, on) => { on ? classes.add(c) : classes.delete(c); } }, ...props };
}

// 一列消息：每条消息上面有 24px 的消息头，正文按行数排；折叠后正文只有 maxHeight 那么高。log 顶边在页面 100px 处。
function chatLog(counts) {
  const log = { scrollTop: 0, getBoundingClientRect: () => ({ top: 100 }) }, search = { value: "" };
  const height = (d) => d.classList.contains("hidden") ? 0
    : 24 + (d.fold.body.style.maxHeight ? parseFloat(d.fold.body.style.maxHeight) : d.lines * LINE);
  const divs = counts.map((lines, i) => {
    const div = element({ lines });
    div.dataset.text = `第${i}条 尾部词${i}`;
    const top = () => 100 - log.scrollTop + divs.slice(0, i).reduce((sum, d) => sum + height(d), 0);
    div.getBoundingClientRect = () => ({ top: top() });
    const body = element({ textContent: "字".repeat(lines * 10), getBoundingClientRect: () => ({ top: top() + 24 }) });
    body.rects = () => div.classList.contains("hidden") ? [] : Array.from({ length: div.lines }, (_, n) => {
      const y = top() + 24 + n * LINE;
      return { top: y + 2, bottom: y + 18, height: 16 };
    });
    div.fold = { body, more: element({ hidden: true }), rows: 0, long: false, height: 0, chars: 0, open: false, hit: false };
    return div;
  });
  const document = {
    createRange: () => ({ selectNodeContents(node) { this.node = node; }, getClientRects() { return this.node.rects(); } }),
    createTreeWalker: (body) => { let used = false; return { currentNode: body, nextNode: () => !used && (used = true) }; },
  };
  const context = vm.createContext({ document, $: (id) => ({ log, search })[id] });
  vm.runInContext([chatTr, LIMITS, ...["mergeRows", "textRows", "showFold", "fitFolds", "toggleFold", "applySearch"].map(fn)].join("\n"), context);
  return { log, search, divs, context };
}
const shown = ({ fold }) => ({ clip: fold.body.classList.contains("clip"), height: fold.body.style.maxHeight, more: fold.more.hidden ? null : fold.more.textContent,
  expanded: fold.more["aria-expanded"] });

test("正好 8 行不折，9 行只露前 6 行；按钮写明约多少字", () => {
  const { divs, context } = chatLog([1, 8, 9, 40]);
  context.fitFolds(divs);
  for (const d of divs.slice(0, 2)) assert.deepEqual([shown(d).clip, shown(d).height, shown(d).more], [false, "", null]);
  // 第 6 行的下边是 5 × 20 + 18，再留 2px：不会切掉半行
  assert.deepEqual(shown(divs[2]), { clip: true, height: "120px", more: "展开全文（约 90 字）", expanded: "false" });
  assert.deepEqual(shown(divs[3]), { clip: true, height: "120px", more: "展开全文（约 400 字）", expanded: "false" });
});

test("同一行里的几块文字（表格的几列、行内代码）只算一行", () => {
  const { context } = chatLog([]);
  const r = (top, bottom) => ({ top, bottom });
  assert.deepEqual(Array.from(context.mergeRows([r(0, 16), r(1, 18), r(0, 17), r(20, 36), r(22, 35), r(40, 56)])), [18, 36, 56]);
  assert.deepEqual(Array.from(context.mergeRows([])), []);
});

test("展开后显示全文，可以再收起；长消息的开头滚过去之后收起，会停在这条消息开头", () => {
  const { log, divs, context } = chatLog([3, 60, 2]);
  context.fitFolds(divs);
  context.toggleFold(divs[1]);
  assert.deepEqual(shown(divs[1]), { clip: false, height: "", more: "收起", expanded: "true" });
  log.scrollTop = 1000;  // 看到消息末尾
  context.toggleFold(divs[1]);
  assert.equal(shown(divs[1]).clip, true);
  assert.equal(divs[1].getBoundingClientRect().top - 100, 16);  // 开头在消息区顶部下方 16px，操作条也看得见
  // 开头本来就看得见时收起，不滚动
  context.toggleFold(divs[1]);
  const before = log.scrollTop;
  context.toggleFold(divs[1]);
  assert.equal(log.scrollTop, before);
  assert.doesNotMatch(fn("toggleFold"), /scrollIntoView/);  // 嵌在工作台里时 scrollIntoView 会连外层页面一起滚
});

test("搜索命中的长消息自动展开，清空后恢复折叠；人自己展开的不受影响", () => {
  const { search, divs, context } = chatLog([30, 30, 2]);
  context.fitFolds(divs);
  const find = (word) => { search.value = word; divs.forEach(context.applySearch); };
  find("尾部词0");
  assert.deepEqual([shown(divs[0]).clip, shown(divs[0]).more], [false, "收起"]);
  assert.deepEqual(divs.map((d) => d.classList.contains("hidden")), [false, true, true]);
  find("");
  assert.deepEqual(divs.map((d) => shown(d).clip), [true, true, false]);
  assert.ok(divs.every((d) => !d.classList.contains("hidden")));
  context.toggleFold(divs[1]);
  find("尾部词1");
  find("");
  assert.deepEqual(divs.map((d) => shown(d).clip), [true, false, false]);
  // 命中时点「收起」：立即收起，不会点了没反应
  find("尾部词0");
  context.toggleFold(divs[0]);
  assert.equal(shown(divs[0]).clip, true);
});

test("藏着的消息先不量，能看见以后再量；宽度变化后行数变少就不再折叠，展开状态保留", () => {
  const { divs, context } = chatLog([20, 20]);
  divs[0].classList.toggle("hidden", true);
  context.fitFolds(divs);
  assert.deepEqual([divs[0].fold.rows, divs[0].fold.more.hidden, divs[1].fold.rows], [0, true, 20]);
  divs[0].classList.toggle("hidden", false);
  context.fitFolds(divs);
  assert.equal(shown(divs[0]).clip, true);
  context.toggleFold(divs[0]);
  divs[1].lines = 7;
  context.fitFolds(divs);
  assert.deepEqual([shown(divs[0]).clip, shown(divs[0]).more], [false, "收起"]);
  assert.deepEqual([shown(divs[1]).clip, shown(divs[1]).more], [false, null]);
  assert.match(script, /new ResizeObserver\([\s\S]*?refitLater\(\);\s*\}\)\.observe\(\$\("log"\)\)/);
  assert.match(script, /data\?\.type !== "nexus-theme"\) return;[\s\S]*?refitLater\(\);\s*\}\);/);  // 字号变了也要重新量
});

test("自己的消息用比背景高一级的灰底；操作条不占位置；输入框默认一行、能拉高，状态和说明在它下面同一行", () => {
  const css = styles(chat);
  assert.match(css, /--bubble-me: var\(--card-alt\)/);
  assert.match(css, /\.msg\.me \.bubble \{ background: var\(--bubble-me\); color: var\(--text\);/);
  assert.match(css, /\.msg \{ position: relative;/);
  assert.match(css, /\.composer textarea \{[^}]*height: calc\(22px \* var\(--fs-scale\) \+ 20px\);[^}]*resize: vertical;/);
  assert.match(chat, /<textarea id="input" rows="1"/);
  assert.match(chat, /<\/textarea>[\s\S]*<div class="comp-foot"><span id="typing" role="status"><\/span><span id="comp-foot"><\/span><\/div>/);
  // 停止描边红字，暂停是安静按钮，两者隔开
  assert.match(chat, /<button id="pause" title=[^>]*>暂停<\/button>\s*<button id="stop" class="danger"/);
  assert.match(css, /#pause \{ background: transparent; border-color: transparent; \}/);
  assert.match(css, /#stop \{ margin-left: 8px; \}/);
  assert.match(css, /--fs-scale[\s\S]*\.search \{[^}]*min-width: calc\(120px \* var\(--fs-scale\)\);/);
  assert.match(chat, /placeholder="搜索本群"/);
});

test("AI 连续发言计数：文字加格子，到上限变成警告色；上限很大时只写数字", () => {
  const ids = Object.fromEntries(["streak", "pips", "pill-streak"].map((id) => [id, element({ replaceChildren(...k) { this.children = k; } })]));
  const context = vm.createContext({ $: (id) => ids[id], el: (tag, props) => ({ tag, ...props }) });
  vm.runInContext(fn("renderStreak"), context);
  const pips = () => ids.pips.children.map((p) => p.className);
  context.renderStreak(2, 3);
  assert.deepEqual([ids.streak.textContent, pips(), ids["pill-streak"].classList.contains("warn")], ["2/3", ["on", "on", ""], false]);
  context.renderStreak(3, 3);
  assert.deepEqual([pips(), ids["pill-streak"].classList.contains("warn")], [["on", "on", "on"], true]);
  context.renderStreak(4, 40);
  assert.deepEqual([ids.streak.textContent, pips()], ["4/40", []]);
});

test("两页脚本完整、没有语法错误，用到的元素 id 在页面上都存在", () => {
  for (const source of [chat, html]) {
    new vm.Script(source.slice(source.indexOf("<script>") + 8, source.lastIndexOf("</script>")));  // 只编译不运行：其他用例只跑到建立连接之前
    const ids = new Set([...source.matchAll(/\bid="([\w-]+)"/g)].map((m) => m[1]));
    const used = new Set([...source.matchAll(/\$\("([\w-]+)"\)/g)].map((m) => m[1]));
    assert.deepEqual([...used].filter((id) => !ids.has(id)), []);
  }
});

test("功能对照表 C01–C57（群聊）都还在", () => {
  const rows = {
    C01: /id="gtitle"/, C02: /gkind"\)\.title = general \? /, C03: /id="notice"/, C04: /id="search" type="search"/, C05: /id="pill-streak"/, C06: /id="pause"/,
    C07: /id="stop"/, C08: /id="delgroup"/, C09: /<dialog id="del-dialog"/, C10: /className: "tsep"/, C11: /function face\(/, C12: /el\("b", null, w\.name\)/,
    C13: /看了 \$\{m\.seen_images\.length\} 张图/, C14: /function md\(/, C15: /className: "btime" \}, hhmm\(m\.timestamp\)[\s\S]*?duration_ms \/ 1000/, C16: /className: "thumbs"/,
    C17: /function replyQuote\(/, C18: /第 \$\{m\.rank\} 个完成/, C19: /span\(`#\$\{m\.id\}`\)/, C20: /"接力" : "并行"/, C21: /↩ #/, C22: /tokens/, C23: /"回复"/, C24: /"转为任务"/,
    C25: /"导入为任务"/, C26: /可导入/, C27: /预览并导入/, C28: /function projectCard\(/, C29: /m\.from === "system"[\s\S]*?div\.append\(text\)/, C30: /正在输入/, C31: /正在整理摘要…[\s\S]*?排队：[\s\S]*?已暂停/,
    C32: /\.msg:hover \.mmeta, \.msg\.open \.mmeta, \.msg:focus-visible \.mmeta/, C33: /id="chips"/, C34: /data-mode="parallel"[\s\S]*data-mode="relay"/, C35: /id="cancelreply"/,
    C36: /的图片一起发给被 @ 的成员/, C37: /id="pending"/, C38: /"paste"[\s\S]*"drop"/, C39: /一次最多/, C40: /id="input"/, C41: /id="send"[^>]*Ctrl \+ Enter/, C42: /id="comp-foot"/,
    C43: /id="info" role="status"/, C44: /id="error" role="alert" title="点击关闭"/, C45: /<dialog id="create-dialog"/, C46: /id="plan-body"/, C47: /id="plan-impl"[\s\S]*id="plan-reviewer"/,
    C48: /id="plan-error"/, C49: /id="members"/, C50: /id="usage"/, C51: /id="usage-note"/, C52: /id="ginfo"/, C53: /nexus-usage/, C54: /atBottom \|\| first/, C55: /全部只读/,
    C56: /任务控制台/, C57: /nexus-theme/,
  };
  assert.equal(Object.keys(rows).length, 57);
  for (const [id, re] of Object.entries(rows)) assert.match(chat, re, id);
});
