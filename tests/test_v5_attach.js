// node --test tests/test_v5_attach.js
// T-146 项目页「添加项目」：预览、确认框、提交结果；设置页修改允许的工作根目录；专用密钥没有授权时。
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { page } = require("./v5_dom");

const payload = "<img src=x onerror=alert(1)>";
const HUB = { hub: { name: "cgm", path: "F:\\CGM" }, error: "", projects: [
  { name: "fresh", path: "F:\\work\\fresh", status: "unattached", label: "未接入", reason: "还没有接入 RelayTern", attach: 'python -m nexus.tools.attach "F:\\work\\fresh"' }] };
const PREVIEW = { path: "F:\\work\\shop", name: "shop", commit_problem: "", token: "t-1", files: [
  { path: ".mcp.json", status: "新建", lines: [], ignored: false }, { path: ".claude/settings.json", status: "新建", lines: [], ignored: true },
  { path: "AGENTS.md", status: "合并", lines: ["-旧的一行", "+# 协作协议", "+" + payload], ignored: false }, { path: "CLAUDE.md", status: "跳过", lines: [], ignored: false }] };
const DONE = { name: "shop", path: "F:\\work\\shop", commit: "0123456789abcdef", uncommitted: "", manual: [], plugin: 'agy plugin install "F:/work/shop/x"', project: { name: "shop" }, problem: "" };

async function open(me = null, hub = HUB) {
  const ui = page(), b = ui.boxes;
  ui.run("refresh = async () => {}");
  ui.state = { project_name: "cgm", tasks: [], me, work_root: "F:\\work", work_root_file: "D:\\data\\work-root.json" };
  ui.renderState(ui.state, null, null);
  ui.reply(hub, hub ? 200 : 404);
  ui.navigate("#projects");
  await ui.flush();
  ui.calls.length = 0;
  ui.all = (tag, box = b["projects-add"]) => Array.from(box.querySelectorAll(tag));
  ui.button = (label, box) => ui.all("button", box).find((n) => ui.text(n).startsWith(label));
  ui.shown = () => ui.text(b["projects-add"]);
  ui.sent = () => ui.calls.splice(0).map((c) => [c[0], c[1], ...(c[2] ? [c[2]] : [])]);
  ui.look = async (data = PREVIEW, status = 200) => {
    ui.reply(data, status);
    ui.button("预览").click();
    await ui.flush();
  };
  return ui;
}

async function filled(data, me) {
  const ui = await open(me);
  ui.button("添加项目").click();
  ui.all("input")[0].value = "F:\\work\\shop";
  await ui.look(data);
  return ui;
}

test("点「添加项目」才有表单；预览逐个列出文件和合并后多出来的内容，按纯文本显示", async () => {
  const ui = await open();
  assert.deepEqual(ui.all("input"), []);
  ui.button("添加项目").click();
  assert.equal(ui.focused(), ui.all("input")[0]);
  ui.all("input")[0].value = "F:\\work\\shop";
  await ui.look();
  assert.deepEqual(ui.sent(), [["POST", "/api/hub/attach/preview", { path: "F:\\work\\shop", name: "" }]]);
  assert.match(ui.shown(), /新建 2 个文件，合并 1 个，跳过 1 个。现在还什么都没写/);
  assert.deepEqual(ui.all("li").map((li) => ui.all("span", li).concat(ui.all("code", li)).map(ui.text).join(" ")),
    ["新建 .mcp.json", "新建 被 .gitignore 忽略，不会提交 .claude/settings.json", "合并 AGENTS.md", "跳过 CLAUDE.md"]);
  assert.equal(ui.text(ui.all("pre")[0]), PREVIEW.files[2].lines.join("\n"));
  assert.match(ui.shown(), /合并后多出来的内容（2 行）/);
  assert.deepEqual(ui.all("img"), []);
});

test("后台刷新不打断输入；改了路径，之前的预览作废", async () => {
  const ui = await filled();
  const input = ui.all("input")[0];
  ui.renderState(ui.state, null, null);
  ui.reply(HUB);
  await ui.run("loadHub()");
  assert.equal(ui.all("input")[0], input);
  assert.equal(input.value, "F:\\work\\shop");
  assert.ok(ui.button("接入"));
  input.value = "F:\\work\\other";
  input.oninput();
  assert.equal(ui.button("接入"), undefined);
});

test("预览不通过时写明原因，没有「接入」按钮，可以改了再试", async () => {
  const ui = await open();
  ui.button("添加项目").click();
  await ui.look({ error: "目标必须是 Git 仓库根目录" }, 400);
  assert.match(ui.shown(), /目标必须是 Git 仓库根目录/);
  assert.equal(ui.button("接入"), undefined);
  await ui.look();
  assert.ok(ui.button("接入") && !/目标必须/.test(ui.shown()));
});

test("预览途中不能重复点、取消或换类型", async () => {
  const ui = await open();
  ui.button("添加项目").click();
  const answer = ui.hold(), look = ui.button("预览");
  look.click();
  assert.ok(look.disabled && ui.button("取消").disabled && ui.all("input").every((n) => n.disabled));
  ui.button("新建项目").click();
  ui.button("添加项目").click();
  await answer(PREVIEW);
  assert.ok(ui.button("接入") && !look.disabled);
  assert.equal(ui.sent().length, 1);
});

test("确认框默认选中「顺便提交这些文件」，写明只在本机、不推送；成功后写结果并重读列表", async () => {
  const ui = await filled(), b = ui.boxes;
  ui.sent();
  ui.button("接入").click();
  assert.equal(ui.topDialog(), "attach-dialog");
  assert.ok(b["attach-commit"].checked && !b["attach-commit"].disabled && b["attach-commit-problem"].hidden);
  const { html } = require("./v5_dom");
  const dialog = html.match(/<dialog id="attach-dialog"[\s\S]*?<\/dialog>/)[0];
  assert.match(dialog, /type="checkbox" checked> 顺便提交这些文件/);
  assert.match(dialog, /只在本机提交，不推送/);
  const answer = ui.hold();
  ui.reply({ ...HUB, projects: [] });
  b["attach-ok"].click();
  assert.ok(b["attach-ok"].disabled && b["attach-cancel"].disabled);
  await answer(DONE);
  assert.deepEqual(ui.sent().slice(0, 2), [["POST", "/api/hub/attach", { path: "F:\\work\\shop", name: "", commit: true, token: "t-1" }], ["GET", "/api/hub/projects"]]);
  assert.ok(!b["attach-dialog"].open);
  assert.match(ui.shown(), /已接入 shop.*已提交（0123456），只在本机，没有推送/);
  await ui.button("复制命令").click();
  assert.deepEqual(ui.copied, [DONE.plugin]);
  ui.button("知道了").click();
  assert.deepEqual(ui.all("section"), []);
});

test("不能提交时取消勾选并写明原因；提交失败时给出手动提交的命令", async () => {
  const ui = await filled({ ...PREVIEW, commit_problem: "这个项目正在合并，请先完成或取消" }), b = ui.boxes;
  ui.sent();
  ui.button("接入").click();
  assert.ok(!b["attach-commit"].checked && b["attach-commit"].disabled && !b["attach-commit-problem"].hidden);
  assert.match(ui.text(b["attach-commit-problem"]), /不能顺便提交：这个项目正在合并/);
  const manual = ['git -C "F:\\work\\shop" add -- ".mcp.json"', 'git -C "F:\\work\\shop" commit -m "chore: 接入 RelayTern" -- ".mcp.json"'];
  ui.reply({ ...DONE, commit: "", uncommitted: "提交失败 " + payload, manual });
  ui.reply(HUB);
  b["attach-ok"].click();
  await ui.flush();
  assert.equal(ui.sent()[0][2].commit, false);
  assert.ok(ui.shown().includes("还没有提交：提交失败 " + payload));
  assert.deepEqual(ui.all("code").map(ui.text), [...manual, DONE.plugin]);
  assert.deepEqual(ui.all("img"), []);
});

test("确认时项目变了：确认框不关，写明要重新预览", async () => {
  const ui = await filled(), b = ui.boxes;
  ui.button("接入").click();
  ui.reply({ error: "和预览时的不一样了，什么都没写。请重新预览，核对以后再确认。" }, 400);
  b["attach-ok"].click();
  await ui.flush();
  assert.ok(b["attach-dialog"].open);
  assert.match(ui.text(b["attach-error"]), /没有接入：和预览时的不一样了/);
  b["attach-cancel"].click();
  assert.ok(!b["attach-dialog"].open);
});

test("登记或启动没成功时照实写", async () => {
  const ui = await filled();
  ui.button("接入").click();
  ui.reply({ ...DONE, project: null, problem: "文件已经写好，但没有登记或启动成功" });
  ui.reply(HUB);
  ui.boxes["attach-ok"].click();
  await ui.flush();
  assert.match(ui.shown(), /没有登记或启动成功/);
  assert.doesNotMatch(ui.shown(), /看板正在启动/);
});

test("列表里「未接入」的项目可以直接接入，路径带过去", async () => {
  const ui = await open();
  ui.button("接入", ui.boxes["projects-panel"]).click();
  assert.equal(ui.all("input")[0].value, "F:\\work\\fresh");
});

async function blank(me) {  // 选了「新建项目」，路径也填好了
  const ui = await open(me);
  ui.button("添加项目").click();
  ui.all("input")[0].value = "F:\\work\\blank";
  ui.button("新建项目").click();
  ui.make = () => ui.all("button").find((n) => ui.text(n) === "新建");
  return ui;
}

test("选「新建项目」：换成「新建」按钮和对应的说明，填好的路径还在；换回来是「预览」", async () => {
  const ui = await blank();
  assert.equal(ui.button("新建项目")["aria-pressed"], "true");
  assert.equal(ui.button("已有项目")["aria-pressed"], "false");
  assert.equal(ui.all("input")[0].value, "F:\\work\\blank");
  const note = (words) => ui.all("p").find((p) => ui.text(p).includes(words));
  assert.ok(!ui.make().hidden && ui.button("预览").hidden && !note("初始化 Git").hidden && note("先预览").hidden);
  assert.deepEqual(ui.sent(), []);  // 只换表单，不发请求
  ui.button("已有项目").click();
  assert.ok(ui.make().hidden && !ui.button("预览").hidden && note("初始化 Git").hidden && !note("先预览").hidden);
  const { html, styles } = require("./v5_dom");
  assert.match(styles(html), /\.add-box \.btn\[hidden\] \{ display: none; \}/);  // 不写这一条，停用的那个按钮还会显示
});

test("新建空项目：点一次就建，途中不能重复点；成功后写结果并重读列表", async () => {
  const ui = await blank(), answer = ui.hold();
  ui.reply({ ...HUB, projects: [] });
  ui.make().click();
  assert.ok(ui.make().disabled && ui.button("取消").disabled && ui.all("input").every((n) => n.disabled));
  assert.match(ui.shown(), /正在新建/);
  await answer({ ...DONE, name: "blank", path: "F:\\work\\blank" });
  assert.deepEqual(ui.sent().slice(0, 2), [["POST", "/api/hub/create", { path: "F:\\work\\blank", name: "" }], ["GET", "/api/hub/projects"]]);
  assert.match(ui.shown(), /已新建 blank.*初始文件已提交（0123456），只在本机，没有推送/);
  assert.deepEqual(ui.all("input"), []);
});

test("新建没成功：原因照实写，填的内容还在，可以改了再试；没等到结果时不说失败", async () => {
  const ui = await blank();
  ui.reply({ error: "目标目录不是空的 " + payload }, 400);
  ui.reply(HUB);
  ui.make().click();
  await ui.flush();
  assert.ok(ui.shown().includes("目标目录不是空的 " + payload));
  assert.deepEqual(ui.all("img"), []);
  assert.ok(!ui.make().disabled && ui.all("input")[0].value === "F:\\work\\blank");
  ui.reply({ ...DONE, name: "blank", project: null, problem: "已经建好并提交，但没有启动成功" });
  ui.reply(HUB);
  ui.make().click();
  await ui.flush();
  assert.match(ui.shown(), /没有启动成功/);
  assert.doesNotMatch(ui.shown(), /看板正在启动/);

  const lost = await blank();
  lost.hold();  // 一直没有回应
  lost.reply(HUB);
  lost.make().click();
  await lost.expire(Infinity);
  assert.match(lost.shown(), /没有等到结果，项目可能已经建好。请先看列表里有没有/);
});

test("专用密钥：没有授权时换成「请本人处理」，有授权时写明只能用工作根目录", async () => {
  const bare = await open({ name: "Jarvis", grants: [] });
  assert.equal(bare.button("接入", bare.boxes["projects-panel"]), undefined);
  bare.reply({ asks: [] });
  bare.button("添加项目 · 请本人处理").click();
  await bare.flush();
  assert.deepEqual(bare.sent()[0], ["POST", "/api/asks", { action: "attach", task: null }]);
  assert.deepEqual(bare.all("input"), []);
  const granted = await open({ name: "Jarvis", grants: ["project"] });
  granted.button("添加项目").click();
  assert.match(granted.shown(), /只能添加 F:\\work 里的项目/);
});

test("不是总入口时没有「添加项目」；「等你确认」的「去处理」打开项目页和设置", async () => {
  const ui = await open(null, null);
  assert.equal(ui.button("添加项目"), undefined);
  assert.equal(ui.run('askPlace("attach")'), "#projects");
  assert.equal(ui.run('askPlace("workroot")'), "#settings");
  assert.equal(ui.run('writeLimit("/api/hub/attach/preview") + writeLimit("/api/hub/attach") + writeLimit("/api/hub/work-root")'), 1215);
});

test("设置页：本人可以修改允许的工作根目录，刷新不打断输入；专用密钥不能改", async () => {
  const ui = await open(), box = ui.run("projectBox"), root = () => ui.all("input", box);
  ui.navigate("#settings");
  await ui.flush();
  assert.deepEqual(root(), []);
  ui.button("修改", box).click();
  assert.equal(root()[0].value, "F:\\work");
  const input = root()[0];
  input.value = "F:\\new";
  ui.renderState(ui.state, null, null);
  assert.equal(root()[0], input);
  ui.sent();
  ui.reply({ error: "没有这个目录" }, 400);
  ui.button("保存", box).click();
  await ui.flush();
  assert.match(ui.text(box), /没有保存：没有这个目录/);
  ui.reply({ work_root: "F:\\new" });
  ui.button("保存", box).click();
  await ui.flush();
  assert.deepEqual(ui.sent().at(-1), ["POST", "/api/hub/work-root", { root: "F:\\new" }]);
  assert.deepEqual(root(), []);
  assert.match(ui.text(box), /允许的工作根目录F:\\new/);
  ui.renderState({ ...ui.state, me: { name: "Jarvis", grants: ["project"] } }, null, null);
  assert.match(ui.text(ui.button("修改", box)), /请本人处理/);
});
