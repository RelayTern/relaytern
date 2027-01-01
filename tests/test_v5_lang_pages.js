// node --test tests/test_v5_lang_pages.js
// 英文界面的其余页面（T-151）：审查、Git、安全、项目、设置、首次使用向导和独立群聊页，按真实顺序打开以后切换语言。
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const { page, chatFull, origin } = require("./v5_dom.js");

const EN = JSON.parse(fs.readFileSync(path.join(__dirname, "../nexus/static/en.json"), "utf8"));
const HAN = /[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]/;
const NOW = Date.now(), ago = (min) => new Date(NOW - min * 60000).toISOString();
const SHA = "9c41d7e2ab5f60318d7fce94b02a6d15e83c7f40";
function store(lang) {
  const data = new Map(lang ? [["nexus:lang", lang]] : []);
  return { getItem: (k) => data.get(k) ?? null, setItem: (k, v) => data.set(k, v), removeItem: (k) => data.delete(k), data };
}

// ---------- 示例数据：后台的说明用英文写，只有后台固定用中文的几个词（文件状态、项目状态这些）留着，它们由 T-152 翻译 ----------

const task = (id, status, more) => ({ id, key: `T-00${id}`, title: `Task ${id}`, spec: "Do it", status, owner: null, implementers: "", has_wip: 0, updated_at: ago(5), created_at: ago(700), ...more });
const TASK = task(1, "approve", { implementers: "codex", claimed_at: ago(30), has_wip: 1 });
const STATE = { me: null, asks: [], tasks: [TASK, task(2, "todo"), task(5, "done", { implementers: "claude", done_commit: "abc1234" })], in_flight: TASK, project_name: "nexus", project: "D:\\demo\\nexus", stale_min: 45, reply_lang: "zh",
  work_root: "D:\\demo", work_root_file: "D:\\data\\work-root.json", flow: { worktree: true, target: "main", problem: "" },
  agents: [["claude", 60, null], ["codex", 12, null], ["agy", 900, ago(-95)]].map(([name, at, limited]) => ({ name, last_seen_at: ago(at), limited_until: limited, memo: limited && "out of quota" })) };
const left = (remaining, min) => ({ remaining, reset: ago(-min) });
const AUTO = { enabled: true, owner: true, halt: "", running: null, runs: 9, daily_runs: 20, max_rounds: 3, dir: "D:\\data\\runs", tasks: { "T-001": { rounds: 2, logs: ["1-codex.log"], calls: { "1-codex": ["API"] } } },
  rules: { commit: SHA, notes: ["auto.toml has uncommitted changes"] }, waiting: { "T-002": "waiting for quota" }, starts: { "T-002": "claude" }, candidates: { "T-002": ["claude"] }, limited: {}, dirs: {}, assignments: {}, same_model: false,
  global: { runs: 13, limit: 50, problem: "", file: "D:\\data\\limits.toml", project_runs: 9, agents: { claude: [{ project: "blog", task: "T-9" }], codex: [], agy: [] }, parallel: { on: true, problem: "" } },
  usage: { claude: { windows: { "5h": left(72, 190), weekly: left(37, 2300) }, at: NOW / 1000 - 2500, stale: true }, codex: { error: "timeout" }, agy: { windows: { "5h": left(100, 260) }, others: { GPT: { "5h": { remaining: 100, reset: null } } }, at: NOW / 1000 } },
  api: { claude: { api: true, today: 1.5, limit: 5, full: false, unknown: 2, freed: 1, problem: "", connection: 1 }, codex: { api: false, problem: "" } },
  check: { running: false, stale: true, result: { state: "fail", passed: 12, failed: 2, names: ["test_a"], ignored: ["runtime/"], leftover: ["x.tmp"], commit: SHA, at: ago(9), seconds: 75, log: true, reason: "",
    runs: [{ where: "sandbox", passed: 12, skipped: 1 }], cleanup: { path: "D:\\check", reason: "in use" } } },
  tests: { "T-001": { command: ["python", "-m", "pytest"], state: "pass", passed: 12, seconds: 75, sandbox: true, runs: [{ where: "sandbox", passed: 12, skipped: 1 }], at: ago(3), stale: false } } };
const PUSH = { branch: "main", remote: "origin", upstream: "main", ahead: 2, behind: 0, problem: null };
const CHAT = { me: null, group: "main", kind: "project", main: "main", project: "nexus", general: true, max: 3, max_images: 8, workdir: "D:\\w", attachments: "D:\\a", everyone: ["所有人", "all"], paused: false, queue: [], running: [], streak: 0, version: 1,
  groups: [{ id: "main", name: "main", kind: "project" }, { id: "ideas", name: "Ideas", kind: "general", created_at: ago(9000) }, { id: "ui", name: "UI", kind: "project", created_at: ago(900) }],
  members: [["claude", "Claude"], ["codex", "Codex"]].map(([key, name]) => ({ key, name, color: "#d97757", aliases: [name, key], image: "path", command: [key, "--model", "m-1"], timeout: 600, avatar: "", model: "m-1" })), messages: [] };
const FILES = [["nexus/static/v5.html", "修改", false, 4, 1], ["README.md", "新增", false, 8, 0], ["docs/a.png", "删除", true, 0, 0]].map(([name, status, binary, added, removed]) => ({ path: name, status, binary, added, removed }));
const HUB = { hub: { name: "nexus", path: "D:\\demo\\nexus" }, error: "", launched: true, boot: "b1", projects: [
  { name: "shop", path: "D:\\demo\\shop", status: "running", label: "后台说运行中", reason: "" }, { name: "notes", path: "D:\\demo\\notes", status: "stopped", label: "后台说已停止", reason: "exit 1", log: ["failed"] },
  { name: "sandbox", path: "D:\\demo\\sandbox", status: "unattached", label: "后台说未接入", reason: "not attached", attach: "python -m nexus.tools.attach x" }] };
const CHECKS = ["Git 命令", "Claude Code", "Claude Code 登录", "Codex CLI", "Codex CLI 登录", "Antigravity CLI", "Antigravity CLI 登录", "跨厂商评审"];
const DOCTOR = { running: false, result: { ok: true, text: "OK", at: ago(4), items: CHECKS.map((name) => ({ name, state: "通过", text: "fine" })) } };
const WORLD = {
  "/api/state": STATE, "/api/trails": { "T-001": [{ actor: "human", action: "create", from_status: null, to_status: "todo", created_at: ago(400) }] }, "/api/auto/state": AUTO, "/api/push/status": PUSH, "/api/chat/state": CHAT,
  "/api/auto/notify": { repo: "demo/nexus", problem: "", checked: ago(1), loaded: true, owner: true },
  "/api/tasks/T-001": { task: TASK, events: [], notes: [], packet: null }, "/api/tasks/1/diff/file": { path: FILES[0].path, status: "修改", binary: false, truncated: true, lines: [{ kind: "hunk", old: null, new: null, text: "@@ -1 +1 @@" }, { kind: "add", old: null, new: 1, text: "x" }] },
  "/api/tasks/1/diff": { files: FILES, problems: [], message: "feat: x (T-001)", version: "v1", key: "T-001", title: "Task 1", implementers: "codex", reviewer: "claude", summary: "" },
  "/api/tasks/1/shots": { before: "T-005", note: "", shots: [{ name: "a-1280.png", status: "changed" }, { name: "b-1280.png", status: "same" }, { name: "c-1280.png", status: "new" }] },
  "/api/git/overview": { ...PUSH, remote_url: "git@x:demo.git", auth: "ssh", dirty: 5, user_name: "", user_email: "demo@example.invalid", head: { hash: "9c41d7e", subject: "feat: x (T-005)" }, problems: ["fetch first"] },
  "/api/git/log": { commits: [0, 1, 2, 3].map((i) => ({ hash: `9c41d7${i}`, subject: `feat: ${i} (T-005)`, author: "Demo", time: ago([3, 125, 4000, 90000][i]), pushed: i >= 2 })), limit: 20, upstream: "main", problem: null },
  "/api/security/overview": { rules: { commit: SHA, notes: ["auto.toml has uncommitted changes"] }, protected: [{ path: ".mcp.json", source: "写死", state: "未改动" }, { path: "templates/", source: "auto.toml 追加", state: "有未提交改动" }], hook_guard: "已配置", local: true,
    tests: { sandbox: true, read: ["D:\\a", "D:\\b"], outside: [] }, events: ["tamper", "agent_limit", "key_use", "api_add", "accept", "other"].map((type, i) => ({ time: ago(i * 60), task_id: i ? null : 1, task: i ? null : "T-001", type, detail: "detail", via: i === 2 ? "Jarvis" : null })), problems: ["not readable"] },
  "/api/security/confirmed": { text: "# 已确认的事实与决策\n\n- 2026-12-01：提交和推送只能由人点按钮。\n- T-001 暂无\n", truncated: true, dirty: true, problems: [] },
  "/api/hub/projects": HUB, "/api/hub/doctor": DOCTOR,
  "/api/auth/keys": { grants: { push: "后台说推送", accept: "后台说验收" }, keys: [{ id: 1, name: "Jarvis", grants: ["push"], created: ago(700) }] },
  "/api/connections": { connections: [{ id: 1, name: "Work", cli: "claude", model: "", daily_usd: 5, prices: null, last4: "a1B2", created: ago(600), problem: "", base_url: "" },
    { id: 2, name: "Mine", cli: "codex", model: "m-2", daily_usd: 2.5, prices: { input: 1, cached: 0.1, output: 8 }, last4: "", created: ago(500), problem: "", base_url: "http://127.0.0.1:11434" }] },
  "/p/shop/api/state": { ...STATE, tasks: [], in_flight: null, project: "D:\\demo\\shop", project_name: "shop" }, "/p/shop/api/auto/state": { ...AUTO, tasks: {}, tests: {} }, "/p/shop/api/auto/ready": { problems: [], enabled: true },
};

async function open(hash, { lang = "zh", world = {}, ...extra } = {}) {
  const local = store(lang), ui = page("", local, false, undefined, "/", { full: true, ...extra });
  world = { ...WORLD, ...world };
  await ui.boot(async (url) => {
    const at = url.split("?")[0], data = at === "/en.json" ? EN : world[at];
    return data === undefined ? { status: 404, data: { error: "no sample for " + at } } : data.error && !data.projects ? { status: 409, data } : { status: 200, data };
  });
  await ui.message("hello");
  ui.navigate(hash);
  await ui.flush();
  // 后台返回的文字照抄：不算漏掉的中文（文件和项目的状态、授权的名称、CONFIRMED.md 的原文）
  const said = new Set();
  (function read(v) { if (typeof v === "string") { said.add(v); for (const line of v.split("\n")) said.add(line.replace(/^- (T-\d+)?/, "")); } else if (v && typeof v === "object") Object.values(v).forEach(read); })(Object.values(world));
  const all = () => Array.from(words(ui.run("document.body")));
  return { ...ui, local, world, all, chinese: () => all().filter((s) => HAN.test(s.replace(/后台说\p{Script=Han}+/gu, "")) && !said.has(s.replace(/^[\w-]+=/, ""))), lang: async (next) => { await ui.run(`setLang("${next}")`); await ui.flush(); } };
}
function* words(node) {  // 页面上所有的文字和属性。切换语言的按钮用另一种语言写，不算
  if (node.nodeType === 3) { yield node.data; return; }
  if (node.id === "lang-switch" || node.role === "radio") return;
  for (const { name, value } of node.attributes) if (typeof value === "string" && name !== "data-key") yield `${name}=${value}`;
  for (const n of node.childNodes) yield* words(n);
}
async function there(ui, what) {  // 切到英文没有中文，再选一次英文结果不变，切回来和原来完全一样
  const before = ui.all();
  await ui.lang("en");
  assert.deepEqual(ui.chinese(), [], what);
  const translated = ui.all();
  await ui.lang("en");
  assert.deepEqual(ui.all(), translated, what);
  await ui.lang("zh");
  assert.deepEqual(ui.all(), before, what);
}

const PAGES = { "#review/T-001": "review-files", "#git": "git-panel", "#git/review": "git-panel", "#git/log": "git-panel", "#git/config": "git-panel", "#security": "security-panel", "#security/confirmed": "security-panel",
  "#security/events": "security-panel", "#projects": "projects-panel", "#settings": "settings-sections", "#guide/1": "guide-body", "#guide/2": "guide-body", "#guide/3": "guide-body", "#guide/4": "guide-body" };

test("审查、Git、安全、项目、设置和向导：英文界面里没有中文，切回来和原来的中文完全一样", async () => {
  for (const [hash, box] of Object.entries(PAGES)) {
    const ui = await open(hash);
    assert.ok(ui.text(ui.boxes[box]).length > 10, hash);  // 真的画出来了
    assert.ok(ui.all().filter((s) => HAN.test(s)).length > 100);
    await there(ui, hash);
    const fresh = await open(hash, { lang: "en" });  // 一开始就是英文的
    assert.equal(fresh.root.lang, "en");
    assert.deepEqual(fresh.chinese(), [], hash + "（直接用英文打开）");
  }
});

test("读不到、没有数据和有问题时的说明也都是英文", async () => {
  const down = Object.fromEntries(["/api/tasks/1/diff", "/api/git/overview", "/api/git/log", "/api/security/overview", "/api/security/confirmed", "/api/hub/projects", "/api/hub/doctor", "/api/auth/keys", "/api/connections", "/api/auto/notify", "/api/push/status"]
    .map((url) => [url, { error: "broken" }]));
  const empty = { "/api/state": { ...STATE, tasks: [], in_flight: null, work_root: "", work_root_file: "", flow: { worktree: false, target: "", problem: "bad flow.toml" } }, "/api/git/log": { commits: [], limit: 20, problem: null }, "/api/hub/doctor": { running: false, result: null },
    "/api/git/overview": { ...WORLD["/api/git/overview"], branch: "", upstream: "", remote: "", remote_url: "", auth: "", head: null, problems: [] }, "/api/push/status": { ...PUSH, branch: "", upstream: "" }, "/api/hub/projects": { ...HUB, projects: [] },
    "/api/security/overview": { ...WORLD["/api/security/overview"], events: [], protected: [], hook_guard: "未找到", local: false, tests: null, rules: null }, "/api/security/confirmed": { text: "", truncated: false, dirty: false, problems: [] },
    "/api/auth/keys": { grants: {}, keys: [] }, "/api/connections": { connections: [] }, "/api/auto/notify": { repo: "", problem: "", checked: null, loaded: true, owner: true },
    "/api/auto/state": { ...AUTO, halt: "未配置自动流转", start_error: "未配置自动流转", enabled: false, tasks: {}, tests: {}, waiting: {}, starts: {}, check: { running: true, stale: false, result: { at: ago(2) } }, usage: {}, api: {}, global: { ...AUTO.global, parallel: { on: false, problem: "unreadable" } } } };
  const other = { "/api/state": { ...STATE, me: { name: "Jarvis", grants: ["push"] } }, "/api/push/status": { ...PUSH, behind: 3 }, "/api/auto/notify": { repo: "demo/nexus", problem: "no gh", checked: null, loaded: false, owner: true },
    "/api/auto/state": { ...AUTO, owner: false, halt: "Stopped by hand", enabled: false, runs: 20, check: { running: false, stale: false, result: null } }, "/api/hub/doctor": { running: true, result: null },
    "/api/tasks/1/diff": { ...WORLD["/api/tasks/1/diff"], files: [], reviewer: null, implementers: "" }, "/api/tasks/1/shots": { before: null, shots: [], note: "none" } };
  for (const [name, world] of Object.entries({ down, empty, other })) for (const hash of Object.keys(PAGES)) await there(await open(hash, { world }), `${name} ${hash}`);
});

test("CONFIRMED.md 的原文不翻译，正好和界面文字相同的也一样", async () => {
  const ui = await open("#security/confirmed", { lang: "en" }), said = ui.text(ui.boxes["security-panel"]);
  assert.ok("暂无" in EN);
  for (const line of ["# 已确认的事实与决策", "2026-12-01：提交和推送只能由人点按钮。", "T-001 暂无"]) assert.ok(said.includes(line), line);
  assert.match(said, /There are uncommitted changes|uncommitted/);
});

test("项目名、密钥和接入的名字、文件名正好和界面文字相同时也不翻译", async () => {
  const same = "安全";
  assert.ok(same in EN && "日志" in EN);
  const world = { "/api/state": { ...STATE, project_name: same }, "/api/auth/keys": { grants: {}, keys: [{ id: 1, name: same, grants: [], created: ago(7) }] },
    "/api/connections": { connections: [{ ...WORLD["/api/connections"].connections[0], name: same }] }, "/api/hub/projects": { ...HUB, projects: [{ ...HUB.projects[0], name: same }] } };
  const ui = await open("#settings", { lang: "en", world }), found = (box) => ui.boxes[box].querySelectorAll("*").filter((n) => n.childNodes.length === 1 && n.childNodes[0].data === same).length;
  assert.equal(found("settings-sections"), 3);  // 项目一节的项目名、专用密钥、API 接入
  const hub = await open("#projects", { lang: "en", world });
  assert.ok(hub.boxes["projects-panel"].querySelectorAll("b").some((n) => n.textContent === same));
});

test("设置页、项目页的表单和确认框都有英文；开着的时候切换语言，填过的都在", async () => {
  const ui = await open("#settings"), inputs = (box) => ui.run(box).querySelectorAll("input"), all = (box) => Array.from(inputs(box));
  const keep = async (box, typed) => {  // typed：输入框的名字 → 填的内容
    for (const [name, value] of Object.entries(typed)) all(box).find((n) => n.name === name).value = value;
    await ui.lang("en");
    assert.deepEqual(ui.chinese(), [], box);
    assert.deepEqual(Object.keys(typed).map((name) => all(box).find((n) => n.name === name).value), Object.values(typed), box);
    await ui.lang("zh");
    assert.deepEqual(Object.keys(typed).map((name) => all(box).find((n) => n.name === name).value), Object.values(typed), box);
  };
  ui.run("openRoot()");
  await keep("rootForm", { "work-root": "名称" });  // 正好是界面文字，也是用户写的
  for (const kind of ["add", "edit", "key"]) {
    ui.run(`openApi("${kind}", ${kind === "add" ? "{}" : "APIS.connections[1]"})`);
    const names = all("apiForm").filter((n) => !["radio", "checkbox"].includes(n.type)).map((n) => n.name);
    assert.ok(names.length, kind);
    await keep("apiForm", Object.fromEntries(names.map((name, i) => [name, "名称" + i])));
  }
  ui.run("closeApi()");
  const dialogs = ["askLogout()", "askRevoke(KEYS.keys[0])", "askApiDelete(APIS.connections[1])", "askApiTry(APIS.connections[0])", 'askLeave("restart")', 'askLeave("stop")', "askStop()"];
  for (const code of dialogs) {
    await ui.run(code);
    await ui.flush();
    const box = ui.boxes[ui.topDialog()];
    assert.ok(box, code);
    await ui.lang("en");
    box.close();
    await ui.run(code);  // 在英文界面里打开
    await ui.flush();
    assert.deepEqual(ui.chinese(), [], code);
    box.close();
    await ui.lang("zh");
  }
});

test("添加项目的表单：换语言时填过的和预览结果都在，确认框是英文", async () => {
  const preview = { path: "D:\\demo\\new", name: "new", commit_problem: "", token: "t", files: [{ path: ".mcp.json", status: "新建", lines: [], ignored: true }, { path: "AGENTS.md", status: "合并", lines: ["+x"], ignored: false }, { path: "CLAUDE.md", status: "跳过", lines: [], ignored: false }] };
  const ui = await open("#projects", { world: { "/api/hub/attach/preview": preview } }), box = ui.boxes["projects-add"], button = (label) => box.querySelectorAll("button").find((b) => b.textContent.startsWith(label));
  button("添加项目").click();
  const [folder, name] = box.querySelectorAll("input").filter((n) => n.type !== "radio");
  folder.value = "名称";
  name.value = "日志";
  await ui.lang("en");
  assert.deepEqual(ui.chinese(), []);
  const now = () => Array.from(box.querySelectorAll("input")).filter((n) => n.type !== "radio").map((n) => n.value);
  assert.deepEqual(now(), ["名称", "日志"]);
  button("Preview").click();
  await ui.flush();
  assert.match(box.textContent, /\.mcp\.json/);
  assert.deepEqual(ui.chinese(), []);
  await ui.lang("zh");
  assert.deepEqual(now(), ["名称", "日志"]);
  assert.match(box.textContent, /新建 1 个文件，合并 1 个，跳过 1 个/);
  await ui.lang("en");
  ui.run('askAttach(null, { path: "x" })'.replace("null", JSON.stringify(preview)));
  assert.ok(ui.boxes["attach-dialog"].open);
  assert.deepEqual(ui.chinese(), []);
});

test("审查页：换语言不重新读，勾选、正在看的文件和范围都在", async () => {
  const ui = await open("#review/T-001"), b = ui.boxes, checks = () => Array.from(b["review-files"].querySelectorAll("input"), (c) => !!c.checked);
  b["review-files"].querySelectorAll("input")[1].check();
  await ui.run("review.move(1)");
  await ui.flush();
  const calls = ui.calls.length, at = ui.run("review.index");
  assert.equal(at, 1);
  await ui.lang("en");
  assert.deepEqual([checks(), ui.run("review.index")], [[false, true, false], 1]);
  assert.equal(b["review-count"].textContent, "Files you reviewed: 1 / 3");
  assert.equal(b["review-files"].querySelectorAll("input")[0]["aria-label"], "Reviewed nexus/static/v5.html");
  assert.deepEqual(ui.chinese(), []);
  await ui.lang("zh");
  assert.deepEqual([checks(), b["review-count"].textContent], [[false, true, false], "人工审查进度 1 / 3"]);
  assert.deepEqual(ui.calls.slice(calls).map((c) => c[1]), ["/en.json"]);
});

// ---------- 群聊页 ----------

const PLAN = { ok: true, count: 2 };
const MESSAGES = [
  { id: 1, from: "me", mentions: ["claude"], text: "@Claude hi", mode: "relay", images: ["a.png"] }, { id: 2, from: "claude", text: "long\n".repeat(40), reply_to: 1, duration_ms: 48210, model: "m-1", usage: { input_tokens: 41200, cached_input_tokens: 30100, output_tokens: 860, cost_usd: 0.41 }, rank: 1 },
  { id: 3, from: "system", text: "Codex failed", reply_to: 1 }, { id: 4, from: "codex", text: "T1: x", reply_to: 1, duration_ms: 900, model: "m-2", usage: { input_tokens: 10, output_tokens: 1 }, rank: 2, plan_check: PLAN },
  { id: 5, from: "claude", text: "```nexus-project```", reply_to: 1, proposal: { name: "shop", path: "D:\\demo\\shop", steps: ["Create a folder"], token: "t" } },
].map((m, i) => ({ mentions: [], reply_to: null, proposal: null, timestamp: ago(3000 - i * 600), ...m }));
async function chatRoom({ messages = MESSAGES, state = {}, routes = {}, lang, ...extra } = {}) {
  const local = store(lang), room = { ...CHAT, messages, ...state };
  const ui = chatFull(async (url) => {
    const at = url.split("?")[0];
    return at === "/en.json" ? EN : at === "/api/chat/state" ? { ...room, messages: room.messages.filter((m) => m.id > Number(/after=(\d+)/.exec(url)?.[1] || 0)) } : at === "/api/state" ? STATE : routes[at] || {};
  }, { localStorage: local, search: "?embed=1", embedded: true, ...extra });
  await ui.flush();
  assert.equal(ui.boxes.error.textContent, "");  // 消息和左右栏都画完了，没有报错
  const all = () => Array.from(words(ui.run("document.body")));
  const say = async (type, data, from = {}) => { for (const fn of ui.listeners[type] || []) await fn({ data, origin, source: ui.parent, ...from }); await ui.flush(); };
  return { ...ui, local, room, all, chinese: () => all().filter((s) => HAN.test(s)), say, lang: (next) => say("message", { type: "nexus-lang", lang: next }) };
}

test("群聊页：项目群和通用群的英文界面里没有中文，切回来和原来完全一样；独立打开的也一样", async () => {
  for (const [name, state] of Object.entries({ project: {}, busy: { paused: true, streak: 3, queue: ["codex"], running: [{ member: "claude", name: "Claude", phase: "reply" }, { member: "codex", name: "Codex", phase: "summary" }] }, empty: { messages: [] }, general: { group: "ideas", kind: "general" }, key: { me: { name: "Jarvis", grants: [] } } }))
    for (const alone of [false, true]) {
      const ui = await chatRoom({ state, rows: 40, ...(alone ? { search: "", embedded: false } : {}) });
      const before = ui.all();
      assert.ok(before.filter((s) => HAN.test(s)).length > 40, name);
      const turn = async (lang) => alone ? (ui.local.data.set("nexus:lang", lang), await ui.say("storage", null, { key: "nexus:lang", newValue: lang })) : ui.lang(lang);
      await turn("en");
      assert.equal(ui.root.lang, "en");
      assert.deepEqual(ui.chinese(), [], `${name} ${alone}`);
      const once = ui.all();
      await turn("en");
      assert.deepEqual(ui.all(), once);
      await turn("zh");
      assert.deepEqual(ui.all(), before, `${name} ${alone}`);
      const fresh = await chatRoom({ state, rows: 40, lang: "en", ...(alone ? { search: "", embedded: false } : {}) });  // 一开始就是英文的
      assert.deepEqual([fresh.root.lang, fresh.chinese(), fresh.root.dataset.wait], ["en", [], undefined], `${name} ${alone}`);
    }
});

test("群聊页：英文的输入提示短到一行写得下，悬停是整句；中文的两处都是原来那句", async () => {
  const ui = await chatRoom(), { input } = ui.boxes, zh = "@成员 提问或讨论。没有 @ 时 AI 不回复。可以粘贴或拖入图片（最多 8 张，每张不超过 5 MB）";
  assert.deepEqual([input.placeholder, input.title], [zh, zh]);
  await ui.lang("en");
  assert.equal(input.placeholder, "AIs reply only to @mentions. Paste or drop images (up to 8, 5 MB each)");
  assert.equal(input.title, "Mention a member with @ to ask or discuss. Without @, the AIs do not reply. You can paste or drop images (up to 8, 5 MB each)");
  // 独立打开、1280 宽时一行大约 636px，14px 的字平均不到 7px 一个；还没读到群聊数据时用的那句也要短。真实排版由截图时的检查（inject.js 的 hints）看
  for (const text of [input.placeholder, EN["@成员 提问或讨论。没有 @ 时 AI 不回复。可以粘贴或拖入图片（每张不超过 5 MB）"]]) assert.ok(text.length <= 80, text);
  await ui.lang("zh");
  assert.deepEqual([input.placeholder, input.title], [zh, zh]);
});

test("群聊页：换语言时正在写的、正在回复的和展开的长消息都在；别的来源发来的切换消息不理", async () => {
  const ui = await chatRoom({ rows: 40 }), { input } = ui.boxes;
  input.value = "名称";
  const more = () => ui.boxes.log.querySelectorAll("button").find((n) => /^(展开全文|收起$|Show all|Show less)/.test(n.textContent)), was = more().textContent;
  more().click();
  const opened = more().textContent;
  assert.notEqual(opened, was);  // 展开、收起换过一次
  await ui.say("message", { type: "nexus-lang", lang: "en" }, { origin: "http://evil.invalid" });
  await ui.say("message", { type: "nexus-lang", lang: "en" }, { source: {} });
  assert.notEqual(ui.root.lang, "en");
  await ui.lang("en");
  assert.deepEqual([ui.root.lang, input.value,more().textContent], ["en", "名称", EN[opened] || "Show all (about 200 characters)"]);
  await ui.lang("zh");
  assert.deepEqual([input.value, more().textContent], ["名称", opened]);
  assert.equal(ui.calls.filter((c) => c[1] === "/en.json").length, 1);
});

test("群聊页的对话框：开着的时候切换语言，填过、选过的都在；正在回复哪一条、正在删哪个会话也写成新语言", async () => {
  const plan = { token: "t", project: "nexus", tasks: [{ key: "T1", title: "One", scope: "s", acceptance: "a", dependencies: [], implementer: "codex" }, { key: "T2", title: "Two", scope: "s", acceptance: "a", dependencies: ["T1"], implementer: "codex" }],
    usage: { codex: { windows: { "5h": { remaining: 12 }, weekly: { error: "no data" } }, stale: true, error: "timeout" } } };
  const ui = await chatRoom({ routes: { "/api/chat/messages/4/plan": plan } }), b = ui.boxes;
  const both = async (what, kept) => {  // 切过去没有中文、切回来和原来一样；kept：填过和选过的
    const before = [ui.all(), kept?.()];
    await ui.lang("en");
    assert.deepEqual([ui.chinese(), kept?.()], [[], before[1]], what);
    await ui.lang("zh");
    assert.deepEqual([ui.all(), kept?.()], before, what);
  };
  ui.run("setReply(byId.get(1))");
  await both("回复");
  for (const code of ["toTask(byId.get(4))", '$("newsession").onclick()', '$("newgroup").onclick()']) {
    ui.run(code);
    assert.ok(b["create-dialog"].open, code);
    b["create-title"].value = "名称";
    b["create-reviewer"].value = "codex";
    b["create-auto"].checked = true;
    await both(code, () => [b["create-title"].value, b["create-spec"].value, b["create-reviewer"].value, b["create-auto"].checked]);
    b["create-dialog"].close();
  }
  await ui.run("previewPlan(byId.get(4))");
  assert.ok(b["plan-dialog"].open && !b["plan-options"].hidden);
  b["plan-auto"].checked = true;
  await both("导入", () => [b["plan-impl"].value, b["plan-auto"].checked, b["plan-ok"].disabled]);
  b["plan-dialog"].close();
  ui.run('askDelete(S.groups[1])');
  assert.ok(b["del-dialog"].open);
  await both("删除");
});
