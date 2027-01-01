// node --test tests/test_v5_projects.js
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { html, page } = require("./v5_dom");

const payload = "<img src=x onerror=alert(1)>";
const hub = {
  hub: { name: "cgm", path: "F:\\CGM" },
  error: "",
  projects: [
    { name: "demo-b", path: "F:\\demo-b-app", status: "running", label: "运行中", reason: "" },
    { name: "demo-a", path: "F:\\Projects\\demo-a", status: "starting", label: "启动中", reason: "" },
    { name: "broken", path: "F:\\broken", status: "stopped", label: "已停止", reason: "看板子进程已退出（退出码 1）",
      log: ["Traceback (most recent call last):", "  " + payload] },
    { name: "fresh", path: "F:\\work\\fresh", status: "unattached", label: "未接入", reason: "还没有接入 RelayTern",
      attach: 'python -m nexus.tools.attach "F:\\work\\fresh"' },
    { name: "gone", path: "F:\\gone", status: "missing", label: "目录不存在", reason: "目录不存在" },
    { name: "dup", path: "F:\\a\\dup", status: "conflict", label: "名称冲突", reason: "有 2 个项目都叫 dup" },
    { name: "solo", path: "F:\\solo", status: "occupied", label: "已有独立看板在运行", reason: "请关掉它后点「启动」" },
  ],
};
const tick = () => new Promise((resolve) => setImmediate(resolve));
function find(node, test) {
  if (typeof node === "string") return [];
  return (test(node) ? [node] : []).concat(Array.from(node.children).flatMap((n) => find(n, test)));
}
const tags = (node, ...names) => find(node, (n) => names.includes(n.tagName));
const rows = (ui) => find(ui.boxes["projects-panel"], (n) => n.className === "hub-row");
const cells = (ui, row) => Array.from(row.children).slice(0, 3).map(ui.text);

async function open(ui, data = hub, status = 200) {
  ui.reply(data, status);
  ui.navigate("#projects");
  await tick();
}

test("顶栏「项目」页签可点，打开只读项目页，离开后恢复", async () => {
  const ui = page(), b = ui.boxes;
  assert.match(html, /<a class="tab" href="#projects" id="tab-projects">(<svg.*?<\/svg>)项目<\/a>/);
  assert.equal(b["tab-projects"]["aria-current"], "false");
  ui.reply(hub);
  b["tab-projects"].click();
  await tick();
  assert.equal(ui.location.hash, "#projects");
  assert.ok(!b["projects-view"].hidden && !b.workspace.hidden);
  for (const id of ["workbench", "execution", "task-view", "git-view", "security-view", "settings-view", "review-view"]) {
    assert.equal(b[id].hidden, true, id);
  }
  assert.equal(b["tab-projects"]["aria-current"], "page");
  assert.equal(b["tab-workbench"]["aria-current"], "false");
  assert.deepEqual(ui.calls, [["GET", "/api/hub/projects", undefined],  // 再读在运行的项目，每行要写自动流转状态（T-079）
    ["GET", "/p/demo-b/api/state", undefined], ["GET", "/p/demo-b/api/auto/state", undefined]]);
  ui.navigate("#");
  assert.ok(b["projects-view"].hidden && !b.workbench.hidden);
  assert.equal(b["tab-projects"]["aria-current"], "false");
  const view = html.match(/<main class="center" id="projects-view"[\s\S]*?<\/main>/)[0];
  assert.doesNotMatch(view, /<(input|textarea|select|form)\b/);  // 只读：没有输入控件
});

test("列表：第一行固定是总入口，每行名称、路径、状态（颜色区分）和原因", async () => {
  const ui = page();
  await open(ui);
  const all = rows(ui);
  assert.equal(all.length, hub.projects.length + 1);
  assert.deepEqual(cells(ui, all[0]), ["cgm（总入口）", "F:\\CGM", "运行中"]);
  assert.deepEqual(all.slice(1).map((r) => cells(ui, r)), hub.projects.map((p) => [p.name, p.path, p.label]));
  const tagOf = (row) => row.children[2].className;
  assert.deepEqual(all.map(tagOf), ["tag ok", "tag ok", "tag warn", "tag err", "tag", "tag err", "tag err", "tag err"]);
  for (const [i, p] of hub.projects.entries()) {
    const reason = find(all[i + 1], (n) => n.className === "reason mut small").map(ui.text);
    assert.deepEqual(reason, p.reason ? [p.reason] : [], p.name);
  }
  // 未接入的项目显示 attach 命令，可以复制
  const fresh = all[4], cmd = hub.projects[3].attach;
  assert.ok(tags(fresh, "CODE").map(ui.text).includes(cmd));
  const copy = tags(fresh, "BUTTON").find((btn) => ui.text(btn) === "复制命令");
  await copy.click();
  assert.deepEqual(ui.copied, [cmd]);
  assert.equal(all.filter((r) => tags(r, "BUTTON").some((btn) => ui.text(btn) === "复制命令")).length, 1);
});

test("「启动」只出现在已停止的项目上（已有独立看板在运行时没有），点击后发 POST 并重新读取", async () => {
  const ui = page(), b = ui.boxes;
  await open(ui);
  const startable = rows(ui).filter((r) => tags(r, "BUTTON").some((btn) => ui.text(btn) === "启动")).map((r) => cells(ui, r)[0]);
  assert.deepEqual(startable, ["broken"]);
  const solo = rows(ui).find((r) => cells(ui, r)[0] === "solo");  // 独立看板还在运行：只显示原因，提示关掉后再启动
  assert.equal(cells(ui, solo)[2], "已有独立看板在运行");
  assert.deepEqual(find(solo, (n) => n.className === "reason mut small").map(ui.text), [hub.projects[6].reason]);
  const start = (name) => tags(rows(ui).find((r) => cells(ui, r)[0] === name), "BUTTON").find((btn) => ui.text(btn) === "启动");
  ui.reply({ ...hub.projects[2], status: "starting", label: "启动中" });
  ui.reply({ ...hub, projects: hub.projects.map((p) => p.name === "broken" ? { ...p, status: "starting", label: "启动中", reason: "" } : p) });
  await start("broken").click();
  assert.deepEqual(ui.calls.filter((c) => c[1].startsWith("/api/hub/")).slice(-2), [["POST", "/api/hub/projects/broken/start", {}], ["GET", "/api/hub/projects", undefined]]);
  assert.equal(cells(ui, rows(ui)[3])[2], "启动中");
  ui.navigate("#");
  await open(ui);  // 重新读到 broken 已停止
  ui.reply({ error: "项目 broken 现在是「运行中」" }, 409);
  ui.reply(hub);
  await start("broken").click();
  assert.equal(ui.text(b["projects-error"]), "启动 broken 失败：项目 broken 现在是「运行中」");
});

test("已停止的项目可以展开日志最后 20 行，按纯文本显示", async () => {
  const ui = page();
  await open(ui);
  const broken = () => rows(ui)[3];
  const toggle = () => tags(broken(), "BUTTON").find((btn) => btn["aria-expanded"] != null);
  assert.equal(ui.text(toggle()), "查看日志（最后 2 行）");
  assert.deepEqual(tags(broken(), "PRE"), []);
  toggle().click();
  assert.equal(toggle()["aria-expanded"], "true");
  assert.equal(ui.text(tags(broken(), "PRE")[0]), hub.projects[2].log.join("\n"));
  ui.renderState({ project_name: "cgm", tasks: [] });  // 重画保留展开状态
  assert.equal(tags(broken(), "PRE").length, 1);
  toggle().click();
  assert.deepEqual(tags(broken(), "PRE"), []);
  for (const r of rows(ui).filter((_, i) => i !== 3)) assert.equal(tags(r, "PRE").length + tags(r, "BUTTON").filter((btn) => btn["aria-expanded"] != null).length, 0);
});

test("接口内容一律按纯文本渲染", async () => {
  const ui = page(), b = ui.boxes;
  const evil = { ...hub, error: payload, projects: hub.projects.map((p) => ({ ...p, name: p.name + payload, path: payload, reason: payload, label: payload })) };
  await open(ui, evil);
  for (const box of ["projects-panel", "hub-list"]) {
    assert.ok(ui.text(b[box]).includes(payload), box);
    assert.deepEqual(tags(b[box], "IMG", "SCRIPT"), [], box);
  }
  ui.navigate("#");
  await open(ui, { error: payload }, 500);
  assert.match(ui.text(b["projects-panel"]), new RegExp("读不到项目列表：" + payload.replace(/[()]/g, "\\$&")));
  assert.deepEqual(tags(b["projects-panel"], "IMG"), []);
  ui.navigate("#");
  await open(ui, { detail: "Not Found" }, 404);
  assert.match(ui.text(b["projects-panel"]), /不是总入口/);
  assert.equal(rows(ui).length, 1);  // 只剩总入口自己那一行
});

test("左栏「项目」分组列出总入口和所有项目，每个后面一个状态点；运行中的可以切换（H2），其余不能点", async () => {
  const ui = page(), b = ui.boxes;
  const header = () => ui.buttons(b["workspace-groups"]).find((btn) => btn["aria-controls"] === "project");
  assert.equal(ui.text(header()), "项目 1");
  assert.deepEqual(Array.from(b["hub-list"].children), []);
  await open(ui);
  ui.navigate("#");
  assert.equal(ui.text(header()), `项目 ${hub.projects.length + 1}`);
  assert.equal(b["proj-link"].href, "#projects");
  const links = Array.from(b["hub-list"].children);
  assert.deepEqual(links.map((a) => [a.tagName, ui.text(a)]), [["A", "cgm（总入口）"], ...hub.projects.map((p) => ["A", p.name])]);
  assert.deepEqual(links.map((a) => a.href), ["/", "/p/demo-b/", undefined, undefined, undefined, undefined, undefined, undefined]);
  const dots = links.map((a) => a.children[1]);
  assert.deepEqual(dots.map((d) => d.className), ["dot ok", "dot ok", "dot warn", "dot err", "dot", "dot err", "dot err", "dot err"]);
  assert.deepEqual(dots.map((d) => d["aria-label"]), ["运行中", ...hub.projects.map((p) => p.label)]);
  assert.equal(links[3].title, "已停止：看板子进程已退出（退出码 1）");
  assert.deepEqual(links.map((a) => a["aria-disabled"]), [undefined, undefined, "true", "true", "true", "true", "true", "true"]);
  assert.ok(links.slice(2).every((a) => a.onclick === undefined));  // 没在运行：没有链接也没有点击事件
  links[1].click();
  assert.equal(ui.location.href, "/p/demo-b/");
});
