// node --test tests/test_v5_lang.js
// 界面语言（T-150）：界面文字都标出来了、都有英文、变量对得上；换语言不丢正在填的内容；用户和 AI 写的内容不翻译。
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");
const { html, chat, page } = require("./v5_dom.js");

const read = (name) => fs.readFileSync(path.join(__dirname, "../nexus/static", name), "utf8");
const login = read("login.html"), ALL = JSON.parse(read("en.json"));
const { backend, paths, ...EN } = ALL;  // backend、paths：后台提示的句式（T-152），由 test_lang.py 核对
const HAN = /[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]/;
const none = (list) => assert.equal(list.length, 0, `有 ${list.length} 条：\n${list.join("\n")}`);  // 有的话全部列出来

// ---------- 从源码里找界面文字 ----------

// 第几个参数是界面文字（页面里的这些函数会自己 tr 它；settingSection、picker 建的由 FIXED 换）
const MARKS = { tr: [0], trKey: [0], trKeys: "all", failText: [0], disclosure: [0], btn: [0], action: [0], postAction: [3], preview: [2], sessionRequest: [2], syncButton: [1], isSyncing: [1], runSync: [1],
  settingButton: [0], copyButton: [0], settingSection: [0, 1], picker: [1], settingRow: [0], cell: [1], createDialog: [0, 1], showConn: [2] };  // 最后两个是群聊页的
const marked = (call) => !!call && Object.hasOwn(MARKS, call.call) && (MARKS[call.call] === "all" || MARKS[call.call].includes(call.commas));
const literal = (source) => vm.runInNewContext("(" + source + ")");

// 把脚本里含中文的字符串都找出来：{ text, ok, args, top, line }。ok：直接写在上面某个函数的那个参数里，或者是 tr`…`；top：在哪个顶层函数或常量里
function strings(source) {
  const found = [], stack = [];  // stack：没闭合的括号 { open, call, commas, texts }，以及模板字符串 { open: "`", parts, tag, line }
  let i = 0, top = "", last = "", word = "";  // last：上一个有意义的字符；word：上一个词
  const lineOf = (at) => source.slice(0, at).split("\n").length;
  function add(text, at, ok, args = null) {
    if (HAN.test(text)) found.push({ text, ok, args, top, line: lineOf(at) });
    return found.at(-1);
  }
  function direct() {  // 最近的函数调用（跳过只用来分组的括号）和现在是第几个参数
    for (let n = stack.length - 1; n >= 0; n--) if (stack[n].open !== "(" || stack[n].call) return stack[n].open === "(" ? stack[n] : null;
    return null;
  }
  function endTemplate(box) {
    const text = box.parts.reduce((all, part, n) => `${all}{${n - 1}}${part}`);
    const plain = box.parts.length === 1 && marked(direct());
    add(text, box.at, box.tag || plain, box.tag ? box.parts.length - 1 : null);
  }
  function template() {  // 读模板字符串的一段，停在 ${ 或结尾
    const from = i;
    while (source[i] !== "`" && !(source[i] === "$" && source[i + 1] === "{")) i += source[i] === "\\" ? 2 : 1;
    stack.at(-1).parts.push(literal("`" + source.slice(from, i) + "`"));
    if (source[i] === "`") { i++; endTemplate(stack.pop()); last = "`"; word = ""; }
    else { i += 2; stack.push({ open: "${" }); last = "{"; word = ""; }
  }
  while (i < source.length) {
    const c = source[i], two = source.slice(i, i + 2);
    if (/\s/.test(c)) { i++; continue; }
    if (two === "//") { i = source.indexOf("\n", i); if (i < 0) break; continue; }
    if (two === "/*") { i = source.indexOf("*/", i) + 2; continue; }
    if (/[\w$]/.test(c)) {
      const name = /^[\w$]+/.exec(source.slice(i, i + 200))[0];
      if (!stack.length && ["function", "const", "let", "class"].includes(word)) top = name;
      word = name; last = "a"; i += name.length;
      continue;
    }
    if (c === '"' || c === "'") {
      const at = i;
      for (i++; source[i] !== c; i++) if (source[i] === "\\") i++;
      let text = literal(source.slice(at, ++i));
      for (let more; (more = /^\s*\+\s*("(?:[^"\\]|\\.)*")/.exec(source.slice(i, i + 2000))); i += more[0].length) text += literal(more[1]);  // "实现者：" + "{0}" 是一条
      const call = direct(), one = add(text, at, marked(call));
      if (call?.call === "tr" && call.commas === 0 && one?.text === text) (call.texts ||= []).push(one);
      last = '"'; word = "";
      continue;
    }
    if (c === "`") { stack.push({ open: "`", parts: [], tag: word === "tr", at: i }); i++; template(); continue; }
    if (c === "/" && ("(,=:[!&|?{};>".includes(last) || !last || word === "return")) {  // 正则
      let set = false;
      for (i++; source[i] !== "/" || set; i++) { if (source[i] === "\\") i++; else if (source[i] === "[") set = true; else if (source[i] === "]") set = false; }
      i++;
      last = "a"; word = "";
      continue;
    }
    if ("([{".includes(c)) stack.push({ open: c, call: c === "(" && last === "a" && !["if", "for", "while", "switch", "return", "catch", "await"].includes(word) ? word : "", commas: 0 });
    if (c === "," && stack.length) stack.at(-1).commas++;
    if (")]}".includes(c)) {
      const box = stack.pop();
      if (box.texts) for (const one of box.texts) one.args = box.commas;
      if (box.open === "${") { i++; template(); continue; }
    }
    last = c; word = ""; i++;
  }
  assert.equal(stack.length, 0);
  return found;
}

// 页面里写好的文字和属性：{ text, inside }，inside 是包着它的所有 id
function written(source) {
  const found = [], open = [];
  for (const [, end, tag, rest, words] of source.replace(/<!--[\s\S]*?-->/g, "").matchAll(/<(\/?)(\w+)([^>]*)>|([^<]+)/g)) {
    if (words !== undefined) { if (HAN.test(words)) found.push({ text: words.trim(), inside: open.map((n) => n.id) }); continue; }
    if (end) { open.length = open.findLastIndex((n) => n.tag === tag); continue; }
    const node = { tag, id: rest.match(/\bid="([^"]+)"/)?.[1] };
    for (const [, value] of rest.matchAll(/="([^"]*)"/g)) if (HAN.test(value)) found.push({ text: value, inside: [...open.map((n) => n.id), node.id] });
    if (!rest.endsWith("/") && !["input", "br", "hr", "img"].includes(tag)) open.push(node);
  }
  return found;
}

const inScript = (source) => Array.from(source.matchAll(/<script>([\s\S]*?)<\/script>/g), (m) => ({ code: m[1], line: source.slice(0, m.index).split("\n").length - 1 }));
const [{ code, line: first }] = inScript(html);
const texts = strings(code).map((s) => ({ ...s, line: s.line + first }));
const statics = written(html.slice(html.indexOf("<body>"), html.indexOf("<script>")));

const chatTexts = inScript(chat).flatMap(({ code, line }) => strings(code).map((s) => ({ ...s, line: s.line + line })));
const chatStatics = written(chat.slice(chat.indexOf("<body>"), chat.indexOf("<script>")));
const loginTexts = [...written(login.replace(/<script>[\s\S]*?<\/script>/g, "")).map((s) => ({ ...s, ok: true })), ...inScript(login).flatMap(({ code }) => strings(code))];

// 没有直接写在 tr 里、但显示前会 tr 的：别的测试按原文核对这几处的写法，或者同一个值还要用来判断
const SHOWN = { UNCONFIGURED: ["未配置自动流转"], usageWindows: ["5 小时", "每周"], detailTabs: ["规格", "笔记", "事件时间线", "交接包原文"], assignmentFields: ["实现者", "评审者"],
  assignmentControls: ["实现者"], taskCard: ["查看交接包"], dirInfo: ["评审", "返工", "第一次实现", "全量测试"],
  GIT_TABS: ["仓库概览", "变更审查", "提交历史", "配置与规则"], gitOverview: ["远程地址", "连接方式"], SEC_TABS: ["防线状态", "已确认决策", "安全事件"], securityDefense: ["路径", "来源", "状态"],
  securityEvents: ["查看交接包", "安全事件"], renderProjectsView: ["项目列表"], loadReview: ["已审查 {0}", "二进制"], themeLabels: ["跟随系统"] };
// 不是界面文字：和后台返回的内容比较、当作设置里某一节的名字、用另一种语言写的切换按钮，以及复制给 AI 的指令（一律用中文原文）
const INNER = { markLang: ["切换到中文", "中"], renderQuotaBar: ["模型与供应商"], howtoLink: ["自动流转"], eventSays: ["已核对"], compared: ["无法比较"], renderGit: ["；", "没有要推送的提交"],
  pauseInfo: ["被标记限流至"], cleanNote: ["待清理"], actionParts: ["已清理"], needsAccept: ["人工验收"], instruction: null, dirInstruction: null,
  pushProblems: ["；", "没有要推送的提交"], gitOverview: ["；"], securityDefense: ["未改动", "已配置", "未找到", "读取失败"], ASK_SETTINGS: ["模型与供应商", "自动流转", "常规", "专用密钥", "登录", "项目"],
  addPreview: ["新建", "合并", "跳过"], guideCheck: ["通过", "不通过", "{0} 登录", "跨厂商评审"], autoLink: ["自动流转"], langOptions: ["简体中文"], trMsg: null, pushText: ["；"] };
// 群聊页：中文的日期另有英文写法；「@所有人」是配置里的写法，要照原样发出去
const CHAT_INNER = { dayTime: ["年", "{0}{1}月{2}日 {3}"], frameTexts: ["所有人"], trMsg: null };
const holes = (text) => [...new Set(text.match(/\{\d+\}/g))].sort().join();

test("界面文字都用 tr 标出来了：看板的所有页面和确认框、独立群聊页、登录页", () => {
  const listed = (table, s) => Object.hasOwn(table, s.top) && (table[s.top] === null || table[s.top].includes(s.text));
  for (const [found, ...tables] of [[texts, SHOWN, INNER], [chatTexts, CHAT_INNER]]) {
    none(found.filter((s) => !s.ok && !tables.some((table) => listed(table, s))).map((s) => `第 ${s.line} 行 ${s.top}：${s.text}`));
    none(tables.flatMap(Object.entries).flatMap(([top, words]) => (words || [null])  // 名单里没有多余的
      .filter((text) => !found.some((s) => s.top === top && !s.ok && (text === null || s.text === text))).map((text) => `${top}：${text}`)));
  }
  none(loginTexts.filter((s) => !s.ok).map((s) => s.text));
  assert.ok(texts.filter((s) => s.ok).length > 1000 && statics.length > 120 && chatTexts.filter((s) => s.ok).length > 100 && chatStatics.length > 50);  // 真的找到了，不是什么都没读到
});

test("标出来的都有英文，变量的个数一致；没有用不到的英文", () => {
  const wanted = [...texts.filter((s) => s.ok || SHOWN[s.top]?.includes(s.text)), ...statics, ...chatTexts.filter((s) => s.ok), ...chatStatics, ...loginTexts];
  none([...new Set(wanted.map((s) => s.text))].filter((zh) => !(zh in EN)).map((zh) => JSON.stringify(zh)));
  none(Object.entries(EN).filter(([zh, en]) => holes(zh) !== holes(en)));
  none([...texts, ...chatTexts].filter((s) => s.args !== null && s.args !== undefined && s.args < new Set(s.text.match(/\{\d+\}/g)).size).map((s) => `第 ${s.line} 行：${s.text}`));  // 调用时给够了变量
  none(Object.entries(EN).filter(([, en]) => HAN.test(en)));
  const used = new Set([...texts, ...statics, ...chatTexts, ...chatStatics, ...loginTexts].map((s) => s.text));
  none(Object.keys(EN).filter((zh) => !used.has(zh) && zh !== "登录 RelayTern 接力燕鸥"));
  assert.equal(Object.keys(EN).length, read("en.json").match(/^"/gm).length);  // 没有重复的键
});

// ---------- 打开页面看 ----------

const NOW = Date.now(), ago = (min) => new Date(NOW - min * 60000).toISOString();
function store(lang) {
  const data = new Map(lang ? [["nexus:lang", lang]] : []);
  return { getItem: (k) => data.get(k) ?? null, setItem: (k, v) => data.set(k, v), data };
}
function open(hash = "", { lang, language, ...extra } = {}) {
  const local = store(lang);
  return { ...page(hash, local, false, undefined, "/", { full: true, language, ...extra }), local };
}
async function english(ui) {  // 切到英文；页面这时才读 en.json
  ui.reply(ALL);
  await ui.run('setLang("en", true)');
}
// 页面上所有的文字和属性。切换语言的按钮用另一种语言写，不算
function* words(ui, node) {
  if (node.nodeType === 3) { yield node.data; return; }
  if (node.id === "lang-switch" || node.role === "radio") return;
  for (const { name, value } of node.attributes) if (typeof value === "string") yield `${name}=${value}`;
  for (const n of node.childNodes) yield* words(ui, n);
}
const all = (ui) => Array.from(words(ui, ui.run("document.body")));
const chinese = (ui) => all(ui).filter((s) => HAN.test(s));

const trail = [["human", "create", null, "todo"], ["codex", "claim", "todo", "doing"], ["codex", "submit", "doing", "review"], ["claude", "claim", "review", "reviewing"], ["claude", "review_fail", "reviewing", "todo"],
  ["codex", "claim", "todo", "doing"], ["codex", "handoff", "doing", "todo"], ["codex", "claim", "todo", "doing"], ["codex", "submit", "doing", "review"], ["claude", "claim", "review", "reviewing"], ["claude", "review_pass", "reviewing", "approve"],
  ["human", "done", "approve", "done"]].map(([actor, action, from_status, to_status], i) => ({ id: i + 1, actor, action, from_status, to_status, created_at: ago(600 - i * 30), detail: null, via: null }));
const upTo = (status) => status === "todo" ? trail.slice(0, 1) : status === "blocked" ? [{ ...trail[0], to_status: "blocked" }] : trail.slice(0, trail.findLastIndex((e) => e.to_status === status) + 1);
const task = (id, status, more) => ({ id, key: `T-00${id}`, title: `Task ${id}`, spec: "Do it", status, owner: null, implementers: "", has_wip: 0, updated_at: ago(5), created_at: ago(700), ...more });
const window5 = { remaining: 12, reset: ago(-90) };
function board(status, more = {}, auto = {}) {  // 一个项目：在途任务是 status，另外三组各有一个任务
  const flight = task(1, status, { implementers: "codex", owner: { doing: "codex", reviewing: "claude" }[status] || null, claimed_at: ago(30), has_wip: 1, tamper: true, ...more });
  const tasks = [flight, task(2, "todo"), task(3, "blocked", { waiting_for: ["T-001"] }), task(4, "blocked"), task(5, "done", { implementers: "claude", done_commit: "abc1234" }),
    task(6, "todo", { behind: { count: 2, rules: ["AGENTS.md"], problem: "", held: false, can: true }, prepare: true })];
  const S = { me: null, asks: [{ id: 1, via: "helper", action: "push", name: "push", task: null, missing: "", at: ago(6) }], tasks, in_flight: flight, project_name: "shop", project: "D:\\demo\\shop", stale_min: 45,
    flow: { worktree: true, target: "main", problem: "" }, agents: ["claude", "codex", "agy"].map((name, i) => ({ name, last_seen_at: ago(i * 40 + 1), limited_until: name === "agy" ? ago(-90) : null })) };
  const A = { enabled: true, owner: true, halt: "", running: null, runs: 3, daily_runs: 20, max_rounds: 3, tasks: { "T-001": { rounds: 2, logs: ["1-codex.log"], calls: { "1-codex": ["API"] } }, "T-005": { rounds: 1, logs: [], done: true } },
    global: { runs: 5, limit: 50, problem: "", project_runs: 3, agents: { claude: [{ project: "blog", task: "T-9" }], codex: [], agy: [] } }, waiting: {}, starts: { "T-002": "claude", "T-006": null }, candidates: { "T-002": ["claude"] }, limited: {},
    assignments: Object.fromEntries(tasks.map((t) => [t.key, { implementer: "codex", reviewer: "auto", can_implement: t.status === "todo", can_review: true, auto_start: false }])),
    dirs: { "T-001": { path: "D:\\wt\\T-001", branch: "task/T-001", main: ["review", "implement", "first", "test"].map((role) => ({ at: ago(9), agent: "codex", role, changes: ["a.txt"] })) } },
    usage: { claude: { windows: { "5h": window5, weekly: { remaining: 80, reset: ago(-900) } }, at: NOW / 1000, stale: true }, codex: { error: "timeout" }, agy: { windows: { "5h": { expired: true }, weekly: {} }, others: { GPT: { "5h": window5 } }, at: NOW / 1000 } },
    tests: { "T-001": { command: ["python", "-m", "pytest", "-m", "not slow"], state: "pass", passed: 12, seconds: 75, sandbox: true, runs: [{ where: "sandbox", passed: 12, skipped: 1 }], at: ago(3), stale: false } }, same_model: true, ...auto };
  return [S, A, { branch: "main", remote: "origin", upstream: "main", ahead: 2, behind: 1, problem: null }];
}
const CHAT = { group: "main", project: "shop", general: true, max: 3, groups: [{ id: "main", name: "main", kind: "project" }, { id: "g1", name: "Ideas", kind: "general", created_at: ago(3000) }, { id: "p1", name: "Design", kind: "project" }],
  members: [{ key: "claude", name: "Claude", image: "path", command: ["claude"] }], workdir: "D:\\w", attachments: "D:\\a" };
function show(ui, status, more, auto) {
  const [S, A, P] = board(status, more, auto);
  Object.assign(ui.run("globalThis"), { seed: { C: CHAT, D: { task: S.in_flight, events: upTo(status), notes: [] }, T: Object.fromEntries(S.tasks.map((t) => [t.key, upTo(t.status)])) } });
  ui.run("C = seed.C; group = seed.C.group; D = seed.D; TRAILS = seed.T; H = { hub: { name: 'shop' }, projects: [{ name: 'blog', status: 'running', label: 'up' }] };");
  ui.renderState(S, A, P);
  return S.in_flight;
}

test("默认跟浏览器的语言走：中文浏览器用中文，其他用英文；选过的以选的为准，中文界面不读英文表", async () => {
  const serve = (url) => ({ data: url === "/en.json" ? EN : {}, status: url === "/en.json" ? 200 : 500 });
  for (const [language, lang, want] of [["zh-CN", null, "zh"], ["zh", null, "zh"], ["en-US", null, "en"], ["fr", null, "en"], ["en-US", "zh", "zh"], ["zh-TW", "en", "en"], ["zh-CN", "坏的", "zh"], [undefined, null, "zh"]]) {
    const ui = open("", { language, lang });
    assert.equal(ui.root.dataset.wait, want === "en" ? "" : undefined);  // 英文读到之前不先闪一下中文
    await ui.boot(serve);
    assert.deepEqual([ui.root.lang === "en", ui.boxes["lang-switch"].textContent, ui.boxes["tab-tasks"].textContent.trim(), ui.root.dataset.wait], want === "en" ? [true, "中", "Tasks", undefined] : [false, "EN", "任务", undefined], `${language} ${lang}`);
    assert.equal(ui.calls.some((c) => c[1] === "/en.json"), want === "en");
  }
});

test("读不到英文表时显示中文，不报错；再点一次会重新读", async () => {
  const ui = open();
  show(ui, "doing");
  const before = all(ui);
  ui.reply({ error: "坏了" }, 500);
  await ui.run('setLang("en", true)');
  assert.deepEqual([all(ui), ui.boxes["lang-switch"].textContent, ui.root.lang], [before, "EN", "zh-CN"]);
  ui.reply({ "任务": "Tasks" });  // 只有一条：其他的仍是中文
  await ui.boxes["lang-switch"].click();
  assert.deepEqual([ui.boxes["tab-tasks"].textContent.trim(), ui.boxes["tab-workbench"].textContent.trim(), ui.boxes["lang-switch"].textContent], ["Tasks", "工作台", "中"]);
});

test("首次开工等五小时额度：任务卡、工作台和自动流转面板中英文都写明原因和手动开工办法", async () => {
  const ui = open("#tasks"), reset = "2099-01-01T12:00:00";
  const [s, a, p] = board("done", {}, { first_wait: { claude: { used: 60, limit: 50, reset } } });
  s.in_flight = null;
  a.global.agents.claude = [];
  ui.run("switchView()");
  ui.renderState(s, a, p);
  const check = (pattern) => {
    for (const box of ["task-groups", "task", "auto-panel"]) assert.match(ui.text(ui.boxes[box]), pattern, box);
  };
  check(/Claude 五小时额度已用 60%，超过自动开工上限 50%，01-01 12:00 重置后自动重试.*准备工作目录.*复制指令/);
  await english(ui);
  check(/Claude has used 60% of its five-hour quota.*50% auto-start limit.*Jan 1, 12:00.*Prepare folder.*Copy instructions/);
  assert.equal(ui.run('trMsg("能用的命令行工具有 2 家（Claude Code、Codex CLI）")'), "Working command-line tools: 2 (Claude Code, Codex CLI)");
});

test("英文界面：工作台、任务页和确认框里没有中文；切回来和原来的中文完全一样", async () => {
  for (const status of ["doing", "review", "reviewing", "approve"]) for (const hash of ["", "#tasks"]) {
    const ui = open(hash);
    ui.run("switchView()");
    show(ui, status);
    ui.run("setConn(true)");
    const before = all(ui);
    assert.ok(before.filter((s) => HAN.test(s)).length > 100);
    await english(ui);
    assert.deepEqual(chinese(ui), [], `${status} ${hash}`);
    await english(ui);  // 再选一次英文，结果不变
    const twice = all(ui);
    await ui.run('setLang("en")');
    assert.deepEqual(all(ui), twice);
    await ui.run('setLang("zh", true)');
    assert.deepEqual(all(ui), before, `${status} ${hash}`);
    assert.equal(ui.local.data.get("nexus:lang"), "zh");
  }
});

test("英文界面：停下、未配置、暂停、中断、测试运行中、任务目录、同步和额度这些说明都没有中文", async () => {
  const cases = [["doing", {}, { halt: "Stopped by hand", enabled: false }], ["doing", {}, { interrupted: "T-001", interruption: { agent: "codex", since: ago(20) } }],
    ["doing", {}, { running: { task: "T-001", role: "implement", agent: "codex", since: ago(2), round: 1 }, auto_held: "T-001" }], ["approve", {}, { running: { task: "T-001", role: "test", agent: "nexus", since: ago(2), round: 1 } }],
    ["approve", {}, { tests: { "T-001": null } }], ["approve", { behind: { count: 3, rules: ["AGENTS.md"], problem: "", held: false, can: false } }, {}], ["approve", { merge: { step: "committed", text: "Committed" } }, {}],
    ["review", { behind: { count: 3, rules: [], problem: "", held: true, can: true } }, { runs: 20 }], ["review", {}, { candidates: { "T-001": ["claude"], "T-002": ["claude"] }, limited: { claude: { until: ago(-60), auto: true, origin: "" } } }],
    ["doing", {}, { tasks: { "T-001": { rounds: 3, logs: [], paused: "too many rounds" } } }], ["doing", {}, { api: { claude: { api: true, today: 5, limit: 5, full: true, unknown: 2, freed: 1, problem: "" } } }], ["doing", {}, { global: null, owner: false }]];
  for (const [status, more, auto] of cases) for (const hash of ["", "#tasks"]) {
    const ui = open(hash);
    ui.run("switchView()");
    await english(ui);
    show(ui, status, more, auto);
    assert.deepEqual(chinese(ui), [], JSON.stringify([status, more, auto, hash]).slice(0, 200));
  }
  const ui = open("#tasks");  // 未配置自动流转：停下的原因是后台的固定说法，页面认得，不照抄
  ui.run("switchView()");
  await english(ui);
  show(ui, "doing", {}, { halt: "未配置自动流转", start_error: "未配置自动流转", enabled: false, starts: {}, candidates: {} });
  assert.deepEqual(chinese(ui), []);
  assert.match(ui.boxes["auto-note"].textContent, /Autopilot is not set up/);
});

test("英文界面：详情和各个确认框", async () => {
  const ui = open("#tasks"), clean = (what) => assert.deepEqual(chinese(ui), [], what);
  ui.run("switchView()");
  await english(ui);
  const t = show(ui, "approve");
  ui.reply({ task: t, events: trail.slice(0, -1), notes: [{ kind: "note", agent: "codex", body: "ok", created_at: ago(1) }], packet: "text" });
  await ui.run(`openDetail(S.in_flight)`);
  assert.match(ui.boxes["d-meta"].textContent, /^Needs approval · Builder: Codex · Reviewer: Claude/);
  clean("详情");
  ui.boxes.detail.close();
  for (const [action, label, title] of [["reject", "打回", "Send back T-001"], ["block", "阻塞", "Block T-001"]]) {
    ui.run(`act(S.in_flight, "${action}", "${label}")`);
    assert.equal(ui.boxes["reason-title"].textContent, title);
    clean(action);
    ui.boxes["reason-cancel"].click();
  }
  const sync = (result) => ({ result, count: 2, rules: ["SPEC.md"], both: ["a.txt"], then: "test", choices: { unrelated: "u", review: "r" }, problem: "" });
  for (const p of [{ tests: { command: ["pytest"], passed: 3, seconds: 5 } }, { tests: null, merge: { target: "main", problems: ["dirty"] } }, { committed: true, merge: { target: "main", problems: [] } },
    ...["choose", "review", "test", "keep"].map((result) => ({ tests: null, merge: { target: "main", problems: [] }, sync: sync(result) }))]) {
    ui.reply({ files: [{ status: "M", path: "a.txt" }], task_md: true, message: "feat: x", problems: [], ...p });
    await ui.run("askCommit(S.in_flight)");
    assert.ok(ui.boxes["commit-dialog"].open);
    clean(JSON.stringify(p));
    ui.boxes["commit-cancel"].click();
  }
  ui.reply({ branch: "main", remote: "origin", upstream: "main", remote_url: "git@x", visibility: "public", ahead: 2, commits: [{ hash: "abc", subject: "feat" }], more_commits: 1, files: ["a.txt"], problems: ["behind"], target: {} });
  await ui.run("P.behind = 0; renderPushButton(); askPush()");  // 远程有新提交时按钮点不了
  assert.ok(ui.boxes["push-dialog"].open);
  clean("推送");
  ui.boxes["push-cancel"].click();
  for (const kind of ["project", "general"]) {
    ui.run(`askNewSession("${kind}")`);
    clean("新建" + kind);
    ui.boxes["session-cancel"].click();
    ui.run(`askDeleteSession({ id: "x", name: "Ideas", kind: "${kind}" })`);
    clean("删除" + kind);
    ui.boxes["sessdel-cancel"].click();
  }
  ui.run('askClean(["T-005"]); askStop()');
  clean("清理、立即停止");
});

test("后台的提示显示时翻译（T-152）：被拒绝的操作、停下和暂停的原因、桌面通知；里面的路径和用户内容原样，切回来还是原文", async () => {
  const halt = "检测到受保护路径相对 HEAD 有改动：.nexus/规则.md（已提交）。自动流转已暂停，不再调起任何 CLI。AGENTS.md 是写给 AI 的项目规则，提交过，不要删；想留下改动就提交，不想要就还原。处理完以后，点页面顶部的「自动流转」开关重新打开。";
  const ui = open("#tasks"), paused = "没有可用的评审方（claude 正在 T-009 工作），等你处理";
  ui.run("switchView()");
  show(ui, "doing", {}, { halt, enabled: false, tasks: { "T-001": { rounds: 1, logs: [], paused } } });
  const before = all(ui);
  assert.ok(before.some((s) => s.includes(paused)));
  await english(ui);
  assert.deepEqual(chinese(ui).filter((s) => HAN.test(s.replaceAll(".nexus/规则.md", ""))), []);
  const said = all(ui).join("\n");
  assert.ok(said.includes("Found changes in protected paths, compared with HEAD: .nexus/规则.md (committed)."), said);
  assert.ok(said.includes("No one is available for this step: Review (claude is working on T-009). It needs you"), said);
  assert.equal(ui.run('failText("没有打开", new Error("图片 已停止 不存在。"))'), `${EN["没有打开"]}: The image 已停止 does not exist.`);  // 文件名正好是一句提示
  assert.equal(ui.run('trMsg("没有人写过的一句")'), "没有人写过的一句");  // 认不出的原样
  const items = ui.run('[...noticeItems({ tasks: [], asks: [{ id: 1, via: "推送", name: "推送", task: null }] }, { tasks: {}, halt: "" }).values()]');
  assert.deepEqual(Array.from(items, (i) => i.say), ["推送 asks for “Push” and is waiting for you"]);  // 密钥的名字是人起的，操作名是后台的
  await ui.run('setLang("zh", true)');
  assert.deepEqual(all(ui), before);
  assert.equal(ui.run(`trMsg(${JSON.stringify(halt)})`), halt);
});

test("文件名正好是一句后台提示时原样显示（T-152）：主目录的变化、提交确认框里的问题、体检留下的文件；后台加的说明照样翻译", async () => {
  const same = "已登录";
  assert.ok(same in backend);
  const ui = open("#tasks"), at = ago(9);
  ui.run("switchView()");
  await english(ui);
  assert.equal(ui.run(`trMsg("${same}")`), "signed in");
  const changes = ["HEAD（main 1a → main 2b）", `${same}（已提交）`, same, `${same}（原来没提交的改动不见了）`, "……共 60 项"];
  show(ui, "approve", {}, { dirs: { "T-001": { path: "D:\\wt\\T-001", branch: "task/T-001", main: [{ at, agent: "codex", role: "review", changes }] } } });
  const box = () => ui.boxes["task-groups"].textContent;
  assert.ok(box().includes(`HEAD (main 1a → main 2b), ${same} (committed), ${same}, ${same} (earlier uncommitted changes are gone), … 60 in total`), box());
  ui.reply({ files: [], message: "m", problems: [`暂存区已经有内容，请先清空暂存区：${same}`, `现在的改动和评审通过时不完全相同：a.txt、${same}`], tests: null });
  await ui.run("askCommit(S.in_flight)");
  assert.ok(all(ui).some((s) => s.includes(`· something is already staged. Unstage it first: ${same}\n· the changes differ from what passed the review: a.txt、${same}`)));
  ui.boxes["commit-cancel"].click();
  const left = ui.run(`checkPart({ running: false, stale: false, result: { state: "pass", at: "${at}", names: [], ignored: ["${same}"], leftover: ["未跟踪 ${same}", "（没有查成：${same}）"] } }, false)`).textContent;
  for (const text of [same, `untracked ${same}`, "(Could not check: signed in)"]) assert.ok(left.includes(text), left);
  assert.ok(!left.replace("(Could not check: signed in)", "").includes("signed in"), left);
});

test("用户和 AI 写的内容正好和界面文字相同时也不翻译", async () => {
  const same = { title: "待评审", spec: "暂无", note: "没有在途任务", file: "任务", branch: "推送", group: "会话", project: "项目", log: "日志" };
  for (const zh of Object.values(same)) assert.ok(zh in EN, zh);
  const ui = open("#tasks");
  ui.run("switchView()");
  await english(ui);
  const t = show(ui, "approve", { title: same.title, spec: same.spec }, { tasks: { "T-001": { rounds: 1, logs: [same.log] } } });
  const box = ui.boxes["task-groups"] || ui.boxes["task-view"], named = (key, cls) => Array.from(ui.run("document.body").querySelectorAll("*")).filter((n) => n.className === cls && n.textContent === key);
  assert.ok(named(same.title, "task-title").length >= 2);  // 任务卡和右栏
  assert.ok(box.querySelectorAll("a").some((a) => a.textContent === same.log));
  ui.reply({ task: { ...t, title: same.title }, events: trail.slice(0, 3), notes: [{ kind: "note", agent: "codex", body: same.note, created_at: ago(1) }], packet: same.spec });
  await ui.run("openDetail(S.in_flight)");
  assert.equal(ui.boxes["d-title"].textContent, "T-001 " + same.title);
  assert.deepEqual([ui.boxes["d-spec"].textContent, ui.boxes["d-packet"].textContent], [same.spec, same.spec]);
  assert.ok(ui.boxes["d-notes"].textContent.endsWith(same.note));
  ui.boxes.detail.close();
  ui.reply({ files: [{ status: "M", path: same.file }], message: same.title, problems: [], tests: { command: ["pytest"], passed: 1, seconds: 1 } });
  await ui.run("askCommit(S.in_flight)");
  assert.deepEqual([ui.boxes["commit-files"].textContent, ui.boxes["commit-msg"].value], ["M  " + same.file, same.title]);
  ui.boxes["commit-cancel"].click();
  // 会话名、项目名、分支名，以及在中文界面里先显示出来、再切换语言的
  ui.run(`C = { ...C, groups: [{ id: "main", name: "main", kind: "project" }, { id: "p1", name: "${same.group}", kind: "project" }] }; S.project_name = "${same.project}"; P.branch = "${same.branch}"; render()`);
  const seen = () => [ui.boxes.sessions.querySelectorAll("button").some((b) => b.textContent === same.group), ui.boxes["proj-name"].textContent, ui.boxes.git.textContent.startsWith(same.branch + " → "), ui.boxes["mini-title"].textContent];
  assert.deepEqual(seen(), [true, same.project, true, same.title]);
  await ui.run('setLang("zh")');
  await ui.run('setLang("en")');
  assert.deepEqual(seen(), [true, same.project, true, same.title]);
  assert.equal(ui.run('tr("{0} 不存在", "{0} 待评审")'), "{0} 待评审 does not exist");  // 变量里的 {0} 也原样
});

test("群聊消息的正文正好和界面文字相同时也不翻译", async () => {
  const same = "待评审";
  assert.ok(same in EN);
  const ui = open("", { language: "en-US" });
  await english(ui);
  // 群聊页真正画消息的代码，放在英文看板的同一个环境里运行：tr 和英文表都够得到，正文要是经过翻译这里就会变
  const drawing = chat.slice(chat.indexOf("function el(tag, props"), chat.indexOf("function renderTypers("));
  assert.ok(drawing.includes("function addMessage(m)") && drawing.includes("function md(text)"));
  const log = ui.run(`(() => {
    const log = document.createElement("div"), typers = document.createElement("div");
    log.append(typers);
    document.body.append(log);
    const $ = (id) => ({ log, typers })[id], S = { kind: "project", me: null }, members = { claude: { key: "claude", name: "Claude", command: ["claude"] } };
    const AVATAR = {}, FACE = {}, SEP_MS = 300000, byId = new Map(), applySearch = () => {};
    let lastTs = 0;
    ${drawing}
    const at = new Date().toISOString(), text = ${JSON.stringify(same)};
    for (const m of [{ id: 1, from: "me", text }, { id: 2, from: "claude", text }, { id: 3, from: "system", text }, { id: 4, from: "me", text: "ok", reply_to: 2 }]) addMessage({ ...m, timestamp: at });
    return log;
  })()`);
  const seen = () => {
    const nodes = Array.from(log.querySelectorAll("*")), by = (cls) => nodes.filter((n) => n.className === cls).map((n) => n.textContent);
    return [by("mbody"), by("msg system"), by("quote").map((s) => s === "Reply to #2 · Claude: " + same)];
  };
  const want = [[same, same, "ok"], [same], [true]];
  assert.equal(ui.run(`tr(${JSON.stringify(same)})`), "To review");  // 界面上的这几个字确实是英文
  assert.deepEqual(seen(), want);
  await ui.run('setLang("zh")');
  await ui.run('setLang("en")');
  assert.deepEqual(seen(), want);
});

test("人写的标题和规格正好和模板、示例一字不差，切换语言也不变，提交的也是原文", async () => {
  const example = Object.keys(EN).find((zh) => zh.startsWith("## 需求\n- 在项目根目录")), title = "给 README 加一行说明";
  const templates = Object.keys(EN).filter((zh) => zh.startsWith("## ") && zh !== example);
  assert.ok(example && title in EN && templates.length >= 5);
  const type = (box, value) => { box.value = value; box.oninput(); };  // 输入和粘贴都会触发 input
  for (const [from, to] of [["zh", "en"], ["en", "zh"]]) for (const zh of [example, ...templates]) {
    const ui = open("#tasks"), b = ui.boxes, spec = from === "zh" ? zh : EN[zh], name = from === "zh" ? title : EN[title];
    await english(ui);
    await ui.run(`setLang("${from}")`);
    type(b["nt-title"], name);
    type(b["nt-spec"], spec);
    await ui.run(`setLang("${to}")`);
    assert.deepEqual([b["nt-title"].value, b["nt-spec"].value], [name, spec]);
    ui.reply({ key: "T-009", implementer: "claude", auto_start: true });
    await b.newtask.onsubmit({ preventDefault() {} });
    const [, , body] = ui.calls.find((c) => c[1] === "/api/auto/tasks");
    assert.deepEqual([body.title, body.spec], [name, spec]);
    assert.equal(b["nt-spec"].value, to === "en" ? EN["## 需求\n\n## 验收标准\n- "] : "## 需求\n\n## 验收标准\n- ");  // 创建后重新填的模板又跟着语言走
    await ui.run(`setLang("${from}")`);
    assert.equal(b["nt-spec"].value, from === "en" ? EN["## 需求\n\n## 验收标准\n- "] : "## 需求\n\n## 验收标准\n- ");
  }
  // 向导填的示例没动过：跟着换；改过标题以后，标题不动，规格照旧跟着换
  const ui = open("#tasks"), b = ui.boxes;
  ui.run("firstWanted = true; openFirstTask()");
  assert.deepEqual([b["nt-title"].value, b["nt-spec"].value], [title, example]);
  await english(ui);
  assert.deepEqual([b["nt-title"].value, b["nt-spec"].value], [EN[title], EN[example]]);
  type(b["nt-title"], EN[title]);
  await ui.run('setLang("zh")');
  assert.deepEqual([b["nt-title"].value, b["nt-spec"].value], [EN[title], example]);
});

test("顶栏开关没成功：前面的说明按界面语言，原因照抄；切换语言时跟着换", async () => {
  const ui = open(), shown = () => ui.boxes["auto-panel"].textContent;
  await english(ui);
  show(ui, "doing");
  ui.reply({ error: "待评审" }, 409);  // 后台的原因正好是界面文字，也不翻译
  await ui.run("toggleAuto()");
  assert.ok(shown().endsWith("Autopilot: 待评审"), shown());
  await ui.run('setLang("zh")');
  assert.ok(shown().endsWith("自动流转：待评审"), shown());
  ui.reply({});
  await ui.run("toggleAuto()");
  ui.run("render()");
  assert.doesNotMatch(shown(), /自动流转：待评审/);
});

test("切换语言不丢正在填的内容；没改过的规格模板换成新语言的", async () => {
  const ui = open("#tasks"), b = ui.boxes;
  ui.run("switchView()");
  show(ui, "approve");
  assert.match(b["nt-spec"].value, /^## 需求/);
  await english(ui);
  assert.equal(b["nt-spec"].value, EN["## 需求\n\n## 验收标准\n- "]);
  b.templates.children[1].click();
  assert.equal(b.templates.children[1].textContent, "Bug fix");
  assert.match(b["nt-spec"].value, /^## Steps to reproduce/);
  await ui.run('setLang("zh")');
  assert.match(b["nt-spec"].value, /^## 复现步骤/);
  b.newtask.hidden = false;
  Object.assign(b["nt-title"], { value: "标题" });  // 正好是界面文字，也是用户写的
  Object.assign(b["nt-spec"], { value: b["nt-spec"].value + "，写了一半" });
  Object.assign(b["nt-impl"], { value: "codex" });
  Object.assign(b["nt-reviewer"], { value: "claude" });
  b["nt-auto"].checked = true;
  b.chat.setAttribute("src", "/chat?embed=1");
  const filled = () => ["nt-title", "nt-spec", "nt-impl", "nt-reviewer"].map((id) => b[id].value).concat(b["nt-auto"].checked, b.newtask.hidden, b.chat.getAttribute("src"), ui.location.hash);
  const before = filled();
  b["nt-title"].focus();
  await b["lang-switch"].click();
  assert.equal(ui.root.lang, "en");
  assert.deepEqual([filled(), ui.focused() === b["nt-title"]], [before, true]);
  await b["lang-switch"].click();
  assert.deepEqual([filled(), ui.root.lang], [before, "zh-CN"]);
  assert.deepEqual(ui.calls.map((c) => c[1]), ["/en.json"]);  // 只读一次，也不重新读别的
});

test("设置 → 外观里也能切换，两处的状态一致", async () => {
  const ui = open("#settings");
  show(ui, "doing");
  const options = () => ui.buttons(ui.boxes["settings-sections"]).filter((x) => x.role === "radio");
  assert.deepEqual(options().map((x) => [x.textContent, x["aria-checked"]]), [["简体中文", "true"], ["English", "false"]]);
  ui.reply(EN);
  await options()[1].click();
  assert.deepEqual([options().map((x) => x["aria-checked"]), ui.boxes["lang-switch"].textContent, ui.local.data.get("nexus:lang")], [["false", "true"], "中", "en"]);
  await options()[0].click();
  assert.deepEqual([options().map((x) => x["aria-checked"]), ui.boxes["lang-switch"].textContent, ui.local.data.get("nexus:lang")], [["true", "false"], "EN", "zh"]);
});

test("日期、时间和数量按界面语言显示", async () => {
  const ui = open();
  const say = () => ui.run('[fmtShortTime("2026-01-02T03:04:00"), elapsed(new Date(Date.now() - 125 * 60000).toISOString()), clockText(3725), relativeTime(new Date(Date.now() - 7200000).toISOString())].join("|")');
  assert.equal(say(), "01-02 03:04|2 小时 5 分|1 小时 2 分|2 小时前");
  await english(ui);
  assert.equal(say(), "Jan 2, 03:04|2 h 5 min|1 h 2 min|2 h ago");
});

// ---------- 登录页 ----------

function loginPage({ lang, language, words = EN, answer = {} }, status = 500) {
  const [head, body] = inScript(login).map((s) => s.code);
  const text = (data) => ({ nodeType: 3, data }), nodes = written(login.slice(login.indexOf("<main>"), login.indexOf("</main>"))).map((s) => ({ childNodes: [text(`\n ${s.text} `)] }));
  const boxes = { how: { textContent: "" }, error: { textContent: "" }, key: { value: "nxk_1" }, "key-form": { addEventListener(k, fn) { this.submit = fn; } } };
  const document = { title: "登录 RelayTern 接力燕鸥", documentElement: { className: "", lang: "zh-CN" }, getElementById: (id) => boxes[id], querySelectorAll: () => nodes };
  const context = vm.createContext({ document, window: { addEventListener() {} }, location: { pathname: "/login", hash: "" }, history: {}, AbortSignal, navigator: { language }, localStorage: store(lang),
    fetch: async () => ({ ok: false, status, headers: { get: (name) => name === "X-English" && answer.en ? JSON.stringify(answer.en) : null }, json: async () => answer.error ? { error: answer.error } : {} }) });
  assert.ok(head.includes("const EN = {};"));  // 后台按这一句填进英文
  vm.runInContext(head.replace("const EN = {};", `const EN = ${JSON.stringify(words)};`), context);
  vm.runInContext(body, context);
  return { document, boxes, texts: nodes.map((n) => n.childNodes[0].data.trim()) };
}

test("登录页：语言的规则和看板相同，英文界面没有中文；没有英文时显示中文", async () => {
  for (const [choice, want] of [[{ language: "en-GB" }, true], [{ language: "zh-CN" }, false], [{ lang: "zh", language: "en" }, false], [{ lang: "en", language: "zh-CN" }, true]]) {
    const p = loginPage(choice);
    assert.deepEqual([p.document.documentElement.lang === "en", p.document.title === "Sign in to RelayTern", p.texts.some((s) => HAN.test(s))], [want, want, !want], JSON.stringify(choice));
    p.boxes["key-form"].submit({ preventDefault() {} });
    await new Promise(setImmediate);
    assert.equal(p.boxes.error.textContent, want ? "Could not sign in (HTTP 500)" : "登录失败（HTTP 500）");
  }
  for (const [lang, want] of [["en", "The key is not valid"], ["zh", "密钥无效"]]) {  // 被拒绝的原因：后台一起给了英文（T-152）
    const p = loginPage({ lang, answer: { error: "密钥无效", en: "The key is not valid" } }, 401);
    p.boxes["key-form"].submit({ preventDefault() {} });
    await new Promise(setImmediate);
    assert.equal(p.boxes.error.textContent, want);
  }
  assert.ok(loginPage({ language: "en", words: {} }).texts.includes("用专用密钥登录"));
});
