// node --test tests/test_v5_security.js
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { html, page } = require("./v5_dom");

const payload = "<img src=x onerror=alert(1)>";
const ago = (h) => new Date(Date.now() - h * 3600e3).toISOString();
const overview = {
  protected: [
    { path: ".claude/", source: "写死", state: "有未提交改动" },
    { path: "AGENTS.md", source: "写死", state: "未改动" },
    { path: "templates/" + payload, source: "auto.toml 追加", state: "未改动" },
  ],
  hook_guard: "已配置",
  events: [  // 故意不按时间排：页面按时间倒序显示
    { time: ago(30), task: "T-006", task_id: 6, type: "done_unverified", detail: "a.py 内容不一致" },
    { time: ago(1), task: "T-007", task_id: 7, type: "tamper", detail: "verdict=" + payload },
    { time: ago(5), task: null, task_id: null, type: "agent_limit", detail: "codex limited_until=-" },
  ],
  problems: [],
};
const confirmedText = ["# 已确认的事实与决策", "", "本文件只由人工维护。", "- T-012：十二 A", "- 2026-12-01：没有任务号",
  "- T-049：四九", "- T-012：十二 B", "  续行说明", "- T-100：一百 " + payload, ""].join("\n");
const confirmed = { text: confirmedText, truncated: false, dirty: false, problems: [] };
const tick = () => new Promise((resolve) => setImmediate(resolve));
function find(node, test) {
  if (typeof node === "string") return [];
  return (test(node) ? [node] : []).concat(Array.from(node.children).flatMap((n) => find(n, test)));
}
const tags = (node, ...names) => find(node, (n) => names.includes(n.tagName));

async function enter(ui, hash = "#security", o = overview, c = confirmed) {
  ui.reply(o);
  ui.reply(c);
  ui.navigate(hash);
  await tick();
}

function current(ui) {
  const nav = Array.from(ui.boxes["security-nav"].children);
  return { labels: nav.map(ui.text), selected: nav.filter((a) => a["aria-current"] === "page").map(ui.text), nav };
}

function search(ui, value) {
  ui.boxes["security-search"].value = value;
  ui.boxes["security-search"].oninput();
}

const groups = (ui) => tags(ui.boxes["security-panel"], "H2").map(ui.text);

test("盾牌入口可点，进入后选中，左栏换成三个页签，离开后恢复；顶栏常驻入口", async () => {
  const ui = page(), b = ui.boxes;
  assert.equal(b["tab-security"].href, "#security");
  assert.match(html, /<a class="tab" href="#security" id="tab-security" aria-label="安全" title="安全"><svg/);
  assert.doesNotMatch(html, /已确认决策（后续版本）/);
  assert.match(html, /<a class="tab"[^>]*href="#security"/);
  assert.equal(b["tab-security"]["aria-current"], "false");
  ui.reply(overview);
  ui.reply(confirmed);
  b["tab-security"].click();
  await tick();
  assert.equal(ui.location.hash, "#security");
  assert.ok(!b["security-view"].hidden && !b["security-sidebar"].hidden);
  for (const id of ["workspace", "task-sidebar", "git-sidebar", "workbench", "task-view", "git-view", "execution", "settings-view", "review-view"]) {
    assert.equal(b[id].hidden, true, id);
  }
  assert.equal(b["tab-security"]["aria-current"], "page");
  for (const id of ["tab-workbench", "tab-tasks", "tab-git", "tab-settings"]) {
    assert.equal(b[id]["aria-current"], "false", id);
  }
  assert.deepEqual(current(ui), { ...current(ui), labels: ["防线状态", "已确认决策", "安全事件"], selected: ["防线状态"] });
  assert.deepEqual(ui.calls.map((c) => c[1]), ["/api/security/overview", "/api/security/confirmed"]);
  assert.ok(ui.calls.every((c) => c[0] === "GET"));
  ui.navigate("#");
  assert.ok(b["security-view"].hidden && b["security-sidebar"].hidden && !b.workbench.hidden && !b.workspace.hidden);
  assert.equal(b["tab-security"]["aria-current"], "false");
  assert.equal(b["tab-workbench"]["aria-current"], "page");
});

test("三个页签切换只改地址不重新请求，刷新和后退保留页签", async () => {
  const ui = page(), b = ui.boxes;
  await enter(ui);
  const hashes = ["#security", "#security/confirmed", "#security/events"];
  for (const [i, hash] of hashes.entries()) {
    const link = current(ui).nav[i];
    assert.equal(link.href, hash);
    link.click();
    assert.equal(ui.location.hash, hash);
    assert.deepEqual(current(ui).selected, [current(ui).labels[i]]);
    assert.equal(ui.text(b["security-heading"]), current(ui).labels[i]);
    assert.equal(b["security-search-row"].hidden, hash !== "#security/confirmed");  // 搜索框只在已确认决策页签
    const reload = page(hash);  // 刷新：按地址直接打开对应页签
    assert.ok(!reload.boxes["security-view"].hidden && reload.boxes.workbench.hidden);
    assert.deepEqual(current(reload).selected, [current(ui).labels[i]]);
    assert.equal(reload.boxes["tab-security"]["aria-current"], "page");
  }
  ui.navigate("#security/confirmed");  // 浏览器后退触发 hashchange
  assert.deepEqual(current(ui).selected, ["已确认决策"]);
  assert.equal(ui.calls.length, 2);
  ui.navigate("#security/unknown");  // 不认识的页签按工作台处理
  assert.ok(b["security-view"].hidden && !b.workbench.hidden);
});

test("防线状态：受保护路径表格有改动的行标黄，显示 hook_guard 和固定规则", async () => {
  const ui = page(), b = ui.boxes;
  await enter(ui);
  const rows = Array.from(tags(b["security-panel"], "TBODY")[0].children);
  assert.deepEqual(rows.map((r) => Array.from(r.children, ui.text)), overview.protected.map((p) => [p.path, p.source, p.state]));
  assert.deepEqual(rows.map((r) => r.className), ["warn", "", ""]);
  assert.deepEqual(tags(b["security-panel"], "TH").map(ui.text), ["路径", "来源", "状态"]);
  const text = ui.text(b["security-panel"]);
  assert.match(text, /hook_guard已配置/);
  for (const rule of ["评审方和实现方不同家", "评审期间工作区指纹不能变", "评审通过时记下改动清单，提交和完成时逐个文件核对",
                      "提交和推送只能由你在看板上点按钮", "推送不带 --force", "任务和群聊默认用三家官方 CLI 的会员额度；只有你在设置页改用 API 接入的那一家按量付费，每个接入都有每日费用上限",
                      "Agent 不能提交、推送，也不能调用其他 AI 的 CLI", "群聊成员只读", "hook_guard：读不到任务库时拒绝修改文件"]) {
    assert.ok(text.includes(rule), rule);
  }
  const hook = (state) => find(b["security-panel"], (n) => n.tagName === "SPAN" && ui.text(n) === state)[0].className;
  assert.equal(hook("已配置"), "tag ok");
  ui.navigate("#");
  await enter(ui, "#security", { ...overview, hook_guard: "读取失败", problems: ["HEAD 里的 .claude/settings.json 解析失败（x）"],
    protected: [{ path: ".mcp.json", source: "写死", state: "有未提交改动" }] });
  assert.equal(hook("读取失败"), "tag err");
  assert.match(ui.text(b["security-panel"]), /^· HEAD 里的 \.claude\/settings\.json 解析失败（x）/);
  assert.equal(tags(b["security-panel"], "TBODY")[0].children[0].className, "warn");
});

test("防线状态：写明规则来自哪个提交，没提交的配置改动逐条提示，自动流转用的是旧提交时也写明（T-099）", async () => {
  const ui = page(), b = ui.boxes, commit = "a1b2c3d4e5f6".padEnd(40, "0"), old = "f".repeat(40);
  const show = async (rules, auto) => {
    ui.run(`A = ${JSON.stringify(auto)}`);
    ui.navigate("#");
    await enter(ui, "#security", { ...overview, rules });
    return ui.text(b["security-panel"]);
  };
  const clean = await show({ commit, notes: [] }, null);
  assert.match(clean, /规则来自提交 a1b2c3d4e5f6。/);
  assert.doesNotMatch(clean, /打开开关时读到/);
  assert.doesNotMatch(await show({ commit, notes: [] }, { enabled: true, rules: { commit, notes: [] } }), /打开开关时读到/);
  const text = await show({ commit, notes: [".nexus/auto.toml 有未提交改动", payload] }, { enabled: true, rules: { commit: old, notes: [] } });
  assert.match(text, /打开开关时读到的提交 ffffffffffff。/);
  assert.deepEqual(find(b["security-panel"], (n) => n.className === "git-warn").map(ui.text), [".nexus/auto.toml 有未提交改动", payload]);
  assert.doesNotMatch(await show(null, null), /规则来自提交/);
});

for (const [label, tests, cls, why] of [
  ["已隔离", { sandbox: true, read: ["D:/data"], outside: [] }, "tag ok", /都在沙箱里运行.*沙箱启动不了或自检没通过时，测试不运行.*沙箱里另外能读：D:\/data/],
  ["部分在沙箱外", { sandbox: true, read: [], outside: ["pytest", payload] }, "tag warn", /以你的用户权限运行：pytest <img.*测试不运行/],
  ["没有隔离", { sandbox: false, read: [], outside: [] }, "tag warn", /没有写 sandbox = true，测试以你的用户权限直接运行$/],
  ["没有配置", null, "tag", /没有 \[tests\]，RelayTern 不运行测试$/],
  ["读取失败", { problem: "sandbox 必须是 true 或 false" }, "tag err", /sandbox 必须是 true 或 false$/]]) {
  test(`防线状态写明测试有没有隔离和原因：${label}（T-122）`, async () => {
    const ui = page();
    await enter(ui, "#security", { ...overview, tests });
    const [section] = tags(ui.boxes["security-panel"], "SECTION").filter((s) => ui.text(s).startsWith("测试隔离"));
    const [tag] = find(section, (n) => String(n.className).split(" ")[0] === "tag");
    assert.deepEqual([ui.text(tag), tag.className], [label, cls]);
    assert.match(ui.text(section), why);
    assert.deepEqual(tags(section, "IMG"), []);
  });
}

test("防线状态：有本机的 Claude 设置文件时写明自动调用不读它；本机版本不支持时写明会停下；没有时不显示（T-154）", async () => {
  const ui = page();
  const show = async (local) => {
    ui.navigate("#");
    await enter(ui, "#security", { ...overview, local });
    return ui.text(ui.boxes["security-panel"]);
  };
  assert.match(await show(true), /有 \.claude\/settings\.local\.json，.*自动调用不读它.*运行期间它被新建、修改或删除，照旧停下/);
  assert.match(await show(false), /不支持 --setting-sources.*自动流转会停下.*升级 Claude Code，或者删掉这个文件/);
  for (const none of [null, undefined]) assert.doesNotMatch(await show(none), /settings\.local\.json/);
});

test("设置页的安全分组改成一句说明和「打开安全页」链接", async () => {
  const ui = page("#settings"), b = ui.boxes;
  const card = tags(b["settings-sections"], "SECTION").find((s) => ui.text(s).startsWith("安全"));
  const links = tags(card, "A");
  assert.deepEqual(links.map((a) => [a.href, ui.text(a)]), [["#security", "打开安全页"]]);
  assert.doesNotMatch(ui.text(card), /以 SPEC.md 和代码为准/);
  assert.deepEqual(tags(card, "P").map(ui.text), ["防线状态、固定规则、已确认决策和安全事件都在安全页，只读展示，不能在这里关掉。"]);  // 只有一句说明
  ui.reply(overview);
  ui.reply(confirmed);
  links[0].click();
  await tick();
  assert.ok(!b["security-view"].hidden && b["settings-view"].hidden);
});

test("已确认决策：每条单独成行，T-xxx 标签按任务号倒序分组，dirty 时黄色提示，底部说明只能由人编辑", async () => {
  const ui = page(), b = ui.boxes;
  await enter(ui, "#security/confirmed");
  assert.deepEqual(groups(ui), ["T-100", "T-049", "T-012", "其他（没有任务号）"]);
  const sections = tags(b["security-panel"], "SECTION");
  const lines = (section) => find(section, (n) => n.className === "sec-line").map((line) => Array.from(line.children, ui.text));
  assert.deepEqual(lines(sections[0]), [["# 已确认的事实与决策"], ["本文件只由人工维护。"]]);
  assert.deepEqual(lines(sections[3]), [["T-012", "：十二 A"], ["T-012", "：十二 B\n  续行说明"]]);
  assert.deepEqual(lines(sections[4]), [["2026-12-01：没有任务号"]]);
  assert.deepEqual(find(sections[1], (n) => n.className === "tag").map(ui.text), ["T-100"]);
  assert.deepEqual(find(b["security-panel"], (n) => Array.isArray(n)), []);  // 没有把数组当成子节点塞进去
  const text = ui.text(b["security-panel"]);
  assert.ok(text.endsWith("这个文件只能由你编辑并提交，看板不提供修改入口。"));
  assert.doesNotMatch(text, /有未提交的修改/);
  ui.navigate("#");
  await enter(ui, "#security/confirmed", overview, { ...confirmed, dirty: true, truncated: true });
  const warn = find(b["security-panel"], (n) => n.className === "git-warn").map(ui.text);
  assert.deepEqual(warn, ["有未提交的修改，未提交的内容不生效", "文件超过 200 KB，只显示前 200 KB"]);
});

test("搜索只在页面里过滤，不发请求、不保存，离开安全页后清空", async () => {
  const ui = page(), b = ui.boxes;
  await enter(ui, "#security/confirmed");
  const calls = ui.calls.length;
  search(ui, "四九");
  assert.deepEqual(groups(ui), ["T-049"]);
  search(ui, "t-012");  // 不区分大小写，标签也能搜到
  assert.deepEqual(groups(ui), ["T-012"]);
  search(ui, "续行");
  assert.deepEqual(groups(ui), ["T-012"]);
  assert.equal(find(b["security-panel"], (n) => n.className === "sec-line").length, 1);
  search(ui, "找不到的词");
  assert.match(ui.text(b["security-panel"]), /没有匹配的条目/);
  search(ui, "");
  assert.deepEqual(groups(ui), ["T-100", "T-049", "T-012", "其他（没有任务号）"]);
  search(ui, "一百");
  ui.navigate("#security/events");  // 切页签保留搜索词，但不影响事件
  ui.navigate("#security/confirmed");
  assert.deepEqual(groups(ui), ["T-100"]);
  assert.equal(ui.calls.length, calls);
  ui.navigate("#");
  assert.equal(b["security-search"].value, "");
});

test("安全事件：时间倒序，tamper 标红、done_unverified 标黄，任务号打开交接包，没有事件时提示", async () => {
  const ui = page(), b = ui.boxes;
  await enter(ui, "#security/events");
  const rows = () => find(b["security-panel"], (n) => n.className === "sec-line");
  assert.deepEqual(rows().map((r) => Array.from(r.children, ui.text).slice(1)), [
    ["T-007", "篡改", "verdict=" + payload], ["—", "限流标记", "codex limited_until=-"], ["T-006", "未核对完成", "a.py 内容不一致"]]);
  assert.deepEqual(rows().map((r) => r.children[2].className), ["tag err", "tag", "tag warn"]);
  assert.deepEqual(rows().map((r) => r.children[0].title), [overview.events[1].time, overview.events[2].time, overview.events[0].time]);
  const link = rows()[0].children[1];
  assert.equal(link.tagName, "BUTTON");
  ui.reply({ task: { id: 7, key: "T-007", title: "测试", spec: "规格" }, notes: [], packet: "交接包内容" });
  await link.click();
  assert.deepEqual(ui.calls.at(-1), ["GET", "/api/tasks/7", undefined]);
  assert.ok(b.detail.open);
  assert.equal(ui.text(b["d-packet"]), "交接包内容");
  b.detail.close();
  ui.reply({ error: "任务不存在" }, 400);
  await rows()[2].children[1].click();
  assert.equal(ui.text(b["security-error"]), "打开 T-006 失败：任务不存在");
  ui.navigate("#");
  await enter(ui, "#security/events", { ...overview, events: [] });
  assert.equal(ui.text(b["security-panel"]), "暂无安全事件");
});

test("接口数据一律按纯文本显示", async () => {
  const ui = page(), b = ui.boxes;
  await enter(ui, "#security", { ...overview, problems: [payload] }, { ...confirmed, problems: [payload] });
  for (const hash of ["#security", "#security/confirmed", "#security/events"]) {
    ui.navigate(hash);
    assert.ok(ui.text(b["security-panel"]).includes(payload), hash);
    assert.deepEqual(tags(b["security-panel"], "IMG", "SCRIPT"), [], hash);
  }
  ui.navigate("#");
  ui.reply({ error: payload }, 400);
  ui.reply({ error: payload }, 400);
  ui.navigate("#security");
  await tick();
  assert.equal(ui.text(b["security-panel"]), "读不到安全状态：" + payload);
  ui.navigate("#security/confirmed");
  assert.equal(ui.text(b["security-panel"]), "读不到已确认决策：" + payload);
  assert.deepEqual(tags(b["security-panel"], "IMG"), []);
});

test("视图里除了搜索框没有其他输入控件", async () => {
  const ui = page(), b = ui.boxes;
  const view = html.match(/<main class="center" id="security-view"[\s\S]*?<\/main>/)[0];
  assert.deepEqual(view.match(/<(input|textarea|select)\b[^>]*>/g), ['<input id="security-search" type="search" placeholder="只在本页过滤，不保存、不发请求" autocomplete="off">']);
  assert.doesNotMatch(view, /role="switch"|contenteditable|<form\b/);
  await enter(ui);
  for (const hash of ["#security", "#security/confirmed", "#security/events"]) {
    ui.navigate(hash);
    for (const box of ["security-panel", "security-nav"]) {
      const controls = find(b[box], (n) => ["INPUT", "TEXTAREA", "SELECT", "FORM"].includes(n.tagName)
        || n.role === "switch" || n["aria-checked"] != null || n.type === "checkbox" || n.contenteditable != null);
      assert.deepEqual(controls, [], hash + " " + box);
    }
    const buttons = tags(b["security-panel"], "BUTTON");  // 只有安全事件里的任务号是按钮（打开交接包）
    assert.ok(buttons.every((btn) => btn.className === "sec-task"), hash);
    assert.equal(buttons.length, hash === "#security/events" ? 2 : 0, hash);
  }
});
