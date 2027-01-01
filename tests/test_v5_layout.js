// node --test tests/test_v5_layout.js
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { html, page } = require("./v5_dom");

const tasks = ["doing", "todo", "blocked", "done", "todo"].map((status, id) => ({
  id, key: "T-00" + id, title: "任务" + id, status,
}));
const state = { project_name: "cgm", tasks, in_flight: tasks[0] };

function storage() {
  const data = new Map();
  return { data, getItem: (key) => data.get(key) ?? null, setItem: (key, value) => data.set(key, value) };
}

function layout(hash = "", store = storage()) {
  const ui = page(hash, store), b = ui.boxes;
  ui.renderState(state);
  const nav = () => Array.from(b["task-nav"].children);
  const sections = () => Array.from(b["task-groups"].children);
  const headers = () => ui.buttons(b["workspace-groups"]).concat(
    b["task-view"].hidden ? [] : ui.buttons(b["task-groups"])).filter((btn) => btn["aria-controls"]);
  const content = (btn) => {
    const id = btn["aria-controls"];
    return b[id] || sections().map((s) => s.children[1]).find((node) => node.id === id);
  };
  return { ...ui, b, nav, sections, headers, content, store };
}

test("工作台左栏区分项目群和通用群，进入任务后换成分类导航，右栏让出宽度再恢复", async () => {
  const { b, nav, headers, text, reply, loadChat } = layout();
  reply({ project: "cgm", group: "main", members: [], groups: [
    { kind: "project", id: "main" }, { kind: "general", id: "g1", name: "闲聊" },
    { kind: "general", id: "g2", name: "讨论" },
  ] });
  await loadChat("");
  assert.deepEqual(headers().map(text), ["项目 1", "会话 1", "通用群 2"]);
  assert.equal(text(b["proj-name"]), "cgm");
  assert.equal(text(b.sessions), "项目群（main）");
  assert.equal(text(b["general-groups"]), "闲聊讨论");
  assert.equal(text(b.online), "Agent 在线 0 / 0");
  const workspace = html.match(/<aside [^>]*id="workspace"[^>]*>([\s\S]*?)<\/aside>/)[1];
  assert.match(workspace, /<button [^>]*id="new-session"[^>]*>\+ 新建会话<\/button>/);  // H5：多会话上线，按钮可用
  assert.equal(b["new-session"].disabled, false);
  assert.doesNotMatch(workspace.replace(/title="[^"]*"/g, "") + text(b["workspace-groups"]), /任务|task-links|T-00/);
  assert.match(html, /<aside [^>]*id="task-sidebar"[^>]*>\s*<button [^>]*class="btn primary"[^>]*>\+ 新建任务<\/button>/);
  assert.match(html, /#task-view:not\(\[hidden\]\)\s*\{\s*grid-column: 2 \/ -1/);
  assert.match(html, /@media \(max-width: 1199.98px\)[\s\S]*?#task-view:not\(\[hidden\]\)[^{]*\{ grid-column: 1;/);
  assert.match(html, /aside\.left\[hidden\][^{]*\{ display: none;/);
  function check(tasks) {
    assert.equal(b.workspace.hidden, tasks);
    assert.equal(b["task-sidebar"].hidden, !tasks);
    assert.equal(b.execution.hidden, tasks);
    assert.equal(b["task-view"].hidden, !tasks);
    assert.equal(b[tasks ? "list-feedback" : "current-feedback"].children[0], b["task-error"]);
  }
  check(false);
  b["tab-tasks"].click();
  check(true);
  assert.deepEqual(nav().map(text), ["全部5", "在途1", "待领取2", "已阻塞1", "已完成1"]);
  b["tab-workbench"].click();
  check(false);
});

test("原生分类链接只显示选中的任务，刷新、后退及返回全部保留对应状态", () => {
  const ui = layout("#tasks");
  function check({ b, nav, location, sections, text }, index) {
    assert.equal(b.execution.hidden, true);
    assert.equal(b["tab-tasks"]["aria-current"], "page");
    assert.equal(location.hash, ["#tasks", "#tasks/flight", "#tasks/todo", "#tasks/blocked", "#tasks/done"][index]);
    assert.deepEqual(nav().map((a) => a["aria-current"] === "page"), nav().map((_, i) => i === index));
    if (!index) {
      assert.equal(sections().length, 4);
      assert.ok(sections().every((s) => s.children[1].hidden));
      return;
    }
    assert.equal(sections().length, 1);
    const [head, body] = sections()[0].children;
    assert.equal(head.children[0].tagName, "H2");
    assert.equal(text(head).replace(" ", ""), text(nav()[index]));
    assert.equal(body.hidden, false);
    assert.deepEqual(Array.from(body.children, (card) => text(card).slice(0, 5)),
      [null, ["T-000"], ["T-001", "T-004"], ["T-002"], ["T-003"]][index]);
  }
  check(ui, 0);
  for (const index of [1, 2, 3, 4]) {
    assert.equal(ui.nav()[index].tagName, "A");
    ui.nav()[index].click();
    check(ui, index);
    check(layout(ui.location.hash), index);
  }
  ui.navigate("#tasks/blocked"); // 模拟浏览器后退的 hashchange
  check(ui, 3);
  ui.nav()[0].click();
  check(ui, 0);
  assert.equal(ui.store.data.size, 0);
  assert.deepEqual(ui.calls, []);
});

test("新建表单默认隐藏，展开时滚到表单，收起和刷新保留草稿", () => {
  const { b, renderState } = layout("#tasks");
  const form = b.newtask, toggle = b["nt-toggle"];
  let scrolls = 0;
  form.scrollIntoView = () => scrolls++;
  assert.match(html, /#newtask:not\(\[hidden\]\)\s*\{ display: grid/);
  assert.ok(form.hidden);
  toggle.click();
  assert.equal(toggle["aria-expanded"], "true");
  assert.equal(form.hidden, false);
  b["nt-title"].value = "草稿";
  renderState(state);
  assert.equal(form.hidden, false);
  toggle.click();
  assert.equal(toggle["aria-expanded"], "false");
  assert.equal(form.hidden, true);
  assert.equal(scrolls, 1);
  assert.equal(b["nt-title"].value, "草稿");
});

function checkOpen(ui, btn, open) {
  assert.equal(btn.tagName, "BUTTON");
  assert.equal(btn.type, "button");
  assert.ok(btn["aria-controls"]);
  assert.equal(btn["aria-expanded"], String(open));
  assert.equal(ui.content(btn).hidden, !open);
}

test("会话和通用群默认展开，其他组折叠，按钮同步切换 hidden 和 aria，保留节点，按项目和分组记忆", () => {
  const ui = layout();
  assert.equal(ui.headers().length, 3);
  ui.b["tab-tasks"].click();
  assert.equal(ui.headers().length, 7);
  assert.equal(new Set(ui.headers().map((btn) => btn["aria-controls"])).size, 7);
  for (const btn of ui.headers()) {
    const open = ["sessions", "general-groups"].includes(btn["aria-controls"]);
    checkOpen(ui, btn, open);
    if (open) btn.click();
    const body = ui.content(btn), first = body.children[0];
    btn.click();
    checkOpen(ui, btn, true);
    btn.click();
    checkOpen(ui, btn, false);
    assert.equal(ui.content(btn), body);
    assert.equal(body.children[0], first);
    assert.ok(ui.headers().includes(btn));
    assert.ok([...ui.store.data].some(([key, v]) => key.includes("cgm") && key.includes(body.id) && v === "false"));
    btn.click();
  }
  assert.deepEqual(ui.calls, [["GET", "/api/trails", undefined]]);  // 进任务页时读一次接力线的事件，折叠和展开不再请求
  assert.equal(ui.refreshes(), 0);
  assert.equal(ui.store.data.size, 7);
  ui.headers()[1].click();
  const again = layout("#tasks", ui.store);
  again.headers().forEach((btn, i) => checkOpen(again, btn, i !== 1));
  again.renderState({ ...state, project_name: "other" });
  again.headers().forEach((btn, i) => checkOpen(again, btn, i === 1 || i === 2));
});

test("存储异常或非法值使用分组默认状态，无法写入时仍能手动切换和重绘", () => {
  function fail() { throw Error("禁止存储"); }
  for (const getItem of [fail, () => "bad"]) {
    const store = { getItem, setItem: fail };
    const ui = layout("#tasks", store);
    ui.headers().forEach((btn, i) => checkOpen(ui, btn, i === 1 || i === 2));
    ui.headers()[3].click();
    ui.renderState(state);
    checkOpen(ui, ui.headers()[3], true);
    const reload = layout("#tasks", store);
    reload.headers().forEach((btn, i) => checkOpen(reload, btn, i === 1 || i === 2));
  }
});

test("群聊先加载时的手动选择等看板返回项目名后再保存", async () => {
  const store = storage(), ui = page("", store, false);
  ui.reply({ project: "CGM", group: "main", members: [], groups: [{ kind: "project", id: "main" }] });
  await ui.loadChat("");
  ui.buttons(ui.boxes["workspace-groups"])[0].click();
  const folds = () => [...store.data].filter(([k]) => !k.startsWith("nexus:v5:session:"));  // 上次所在的会话（H5）另外记，不算折叠状态
  assert.equal(folds().length, 0);
  ui.renderState(state);
  assert.equal(ui.boxes.project.hidden, false);
  assert.deepEqual(folds(), [["nexus:v5:cgm:project", "true"]]);
  const reload = layout("", store);
  checkOpen(reload, reload.headers()[0], true);
});

test("SSE 使用的刷新流程更新计数，保留工作台和列表折叠状态、当前分类", async () => {
  const ui = layout();
  async function refresh() {
    ui.reply({ ...state, tasks: tasks.slice(1), in_flight: null });
    ui.reply({ tasks: {} });
    ui.reply(ui.push);
    await ui.refreshPage();
  }
  ui.headers()[0].click();
  ui.b["tab-tasks"].click();
  ui.headers()[4].click();
  await refresh();
  assert.deepEqual(ui.nav().map(ui.text), ["全部4", "在途0", "待领取2", "已阻塞1", "已完成1"]);
  ui.headers().forEach((btn, i) => checkOpen(ui, btn, i <= 2 || i === 4));
  ui.nav()[3].click();
  await refresh();
  assert.equal(ui.location.hash, "#tasks/blocked");
  assert.equal(ui.nav()[3]["aria-current"], "page");
  assert.equal(ui.sections().length, 1);
  assert.match(ui.text(ui.sections()[0]), /T-002/);
  ui.nav()[0].click();
  ui.headers().forEach((btn, i) => checkOpen(ui, btn, i <= 2 || i === 4));
});
