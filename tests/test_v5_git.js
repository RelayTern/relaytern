// node --test tests/test_v5_git.js
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { html, page, styles } = require("./v5_dom");

const payload = "<img src=x onerror=alert(1)>";
const overview = {
  branch: "main", upstream: "main", remote: "origin", ahead: 2, behind: 0, remote_url: "https://example.com/" + payload,
  auth: "https", dirty: 3, user_name: payload, user_email: null, head: { hash: "abc1234", subject: payload }, problems: [],
};
const hoursAgo = (h) => new Date(Date.now() - h * 3600e3).toISOString();
const commits = (n) => Array.from({ length: n }, (_, i) => ({
  hash: "h" + i, subject: payload + i, author: "作者" + payload, time: hoursAgo(2), pushed: [false, true, null][i % 3],
}));
const tick = () => new Promise((resolve) => setImmediate(resolve));
function find(node, test) {
  if (typeof node === "string") return [];
  return (test(node) ? [node] : []).concat(Array.from(node.children).flatMap((n) => find(n, test)));
}
const tags = (node, ...names) => find(node, (n) => names.includes(n.tagName));

async function enter(ui, hash = "#git", o = overview, log = { commits: commits(20) }) {
  ui.reply(o);
  ui.reply({ limit: 20, ...log });
  ui.navigate(hash);
  await tick();
}

function current(ui) {
  const nav = Array.from(ui.boxes["git-nav"].children);
  return { labels: nav.map(ui.text), selected: nav.filter((a) => a["aria-current"] === "page").map(ui.text), nav };
}

test("顶栏 Git 入口可点，进入后选中，左栏换成四个页签，离开后恢复", async () => {
  const ui = page(), b = ui.boxes;
  assert.equal(b["tab-git"].href, "#git");
  assert.match(html, /<a class="tab" href="#git" id="tab-git">(<svg.*?<\/svg>)Git<\/a>/);
  assert.doesNotMatch(html, /aria-label="Git（后续版本）"/);
  ui.reply(overview);
  ui.reply({ commits: commits(3) });
  b["tab-git"].click();
  await tick();
  assert.equal(ui.location.hash, "#git");
  assert.ok(!b["git-view"].hidden && !b["git-sidebar"].hidden);
  for (const id of ["workspace", "task-sidebar", "workbench", "task-view", "execution", "settings-view", "review-view"]) {
    assert.equal(b[id].hidden, true, id);
  }
  assert.equal(b["tab-git"]["aria-current"], "page");
  for (const id of ["tab-workbench", "tab-tasks"]) assert.equal(b[id]["aria-current"], "false");
  assert.deepEqual(current(ui), { ...current(ui), labels: ["仓库概览", "变更审查", "提交历史", "配置与规则"], selected: ["仓库概览"] });
  ui.navigate("#");
  assert.ok(b["git-view"].hidden && b["git-sidebar"].hidden && !b.workbench.hidden && !b.execution.hidden && !b.workspace.hidden);
  assert.equal(b["tab-git"]["aria-current"], "false");
  assert.equal(b["tab-workbench"]["aria-current"], "page");
  assert.deepEqual(ui.calls.map((c) => c[1]), ["/api/git/overview", "/api/git/log?limit=20"]);
});

test("页签切换只改地址不重新请求，刷新和后退保留页签", async () => {
  const ui = page(), b = ui.boxes;
  await enter(ui);
  const hashes = ["#git", "#git/review", "#git/log", "#git/config"];
  for (const [i, hash] of hashes.entries()) {
    const link = current(ui).nav[i];
    assert.equal(link.href, hash);
    link.click();
    assert.equal(ui.location.hash, hash);
    assert.deepEqual(current(ui).selected, [current(ui).labels[i]]);
    assert.equal(ui.text(b["git-heading"]), current(ui).labels[i]);
    const reload = page(hash);  // 刷新：按地址直接打开对应页签
    assert.ok(!reload.boxes["git-view"].hidden && reload.boxes.workbench.hidden);
    assert.deepEqual(current(reload).selected, [current(ui).labels[i]]);
    assert.equal(reload.boxes["tab-git"]["aria-current"], "page");
  }
  ui.navigate("#git/review");  // 浏览器后退触发 hashchange
  assert.deepEqual(current(ui).selected, ["变更审查"]);
  assert.equal(ui.calls.length, 2);
  ui.navigate("#git/unknown");  // 不认识的页签按工作台处理
  assert.ok(b["git-view"].hidden && !b.workbench.hidden);
});

test("概览显示仓库卡片和三个数字，behind 时提示先拉取，推送沿用原确认框", async () => {
  const ui = page(), b = ui.boxes;
  await enter(ui);
  const panel = () => ui.text(b["git-panel"]);
  assert.equal(ui.text(b["git-head"]), "cgm · abc1234 " + payload);  // 项目名和当前提交在标题右侧（T-078）
  assert.match(panel(), /origin \/ main/);
  assert.match(panel(), /HTTPS（Git 凭据管理器）/);
  assert.match(panel(), /main当前分支3待提交文件2待推送提交/);
  assert.match(panel(), /其他项目在各自的看板里管理/);
  assert.doesNotMatch(panel(), /远程有新提交/);
  assert.doesNotMatch(panel(), /接入仓库/);
  ui.navigate("#");
  await enter(ui, "#git", { ...overview, behind: 1 });
  assert.match(panel(), /远程有新提交，请先在命令行拉取/);
  ui.navigate("#");
  await enter(ui, "#git", { ...overview, behind: 1, problems: ["本地没有 origin/main 的远程跟踪分支，无法比较，请在命令行处理"] });
  assert.doesNotMatch(panel(), /远程有新提交/);
  assert.match(panel(), /待提交文件—待推送提交/);

  // 推送按钮和错误框写死在 git-view 里，面板重画不会把它们摘下来（第 1 轮评审：切页签后按钮丢失、刷新抛错）
  const view = html.match(/<main class="center" id="git-view"[\s\S]*?<\/main>/)[0];
  assert.match(view, /<div id="git-layout">\s*<div id="git-actions" class="panel pushbar" hidden>\s*<div id="git-push-text"><\/div>\s*<button[^>]*id="git-push"[^>]*>推送<\/button>\s*<div id="git-push-error"/);
  const push = b["git-push"];
  const mounted = () => !find(b["git-panel"], (n) => n === push || n === b["git-push-error"]).length;
  assert.ok(mounted() && !b["git-actions"].hidden);
  for (const hash of ["#git/log", "#git/review", "#git/config"]) {
    ui.navigate(hash);
    assert.ok(b["git-actions"].hidden && mounted(), hash);
    ui.show("approve", null, { ...ui.push, ahead: 3 });  // 其他页签上 SSE 重画也要能更新推送按钮
    assert.equal(ui.text(push), "推送 3");
  }
  ui.navigate("#git");
  assert.ok(!b["git-actions"].hidden && mounted());
  ui.show();
  assert.equal(ui.text(push), "推送 2");
  ui.reply({ detail: "预览失败" }, 400);
  await push.click();
  assert.equal(ui.text(b["git-push-error"]), "无法推送：预览失败");
  ui.reply({ branch: "dev", remote: "origin", upstream: "dev", ahead: 2, remote_url: "u", visibility: "private",
             commits: [], files: [], problems: [], target: "t" });
  await push.click();
  assert.equal(ui.calls.at(-1)[1], "/api/push/preview");
  assert.ok(b["push-dialog"].open && b["push-ok"].disabled);
  b["push-confirm"].check();
  ui.reply({ pushed: 2, remote: "origin", upstream: "dev" });
  await b["push-ok"].click();
  assert.deepEqual(ui.calls.at(-1), ["POST", "/api/push", { confirmed: true, public_ok: false, target: "t" }]);
  ui.show("approve", null, { ...ui.push, ahead: 0 });
  assert.ok(push.disabled && b["push-btn"].disabled);
});

test("提交历史显示标记和相对时间，「再显示 20 条」最多到 50 条", async () => {
  const ui = page(), b = ui.boxes;
  await enter(ui, "#git/log");
  const rows = () => find(b["git-panel"], (n) => n.className === "git-commit");
  const more = () => tags(b["git-panel"], "BUTTON").find((btn) => ui.text(btn).startsWith("再显示"));
  assert.equal(rows().length, 20);
  assert.deepEqual(Array.from(rows()[0].children, ui.text), ["h0", payload + "0", "作者" + payload, "2 小时前", "未推送"]);
  assert.deepEqual(rows().slice(1, 3).map((r) => ui.text(r.children[4])), ["已推送", "未知"]);
  for (const [limit, n] of [[40, 40], [50, 50]]) {
    assert.equal(ui.text(more()), "再显示 20 条");
    ui.reply({ commits: commits(n), limit });
    await more().click();
    assert.equal(ui.calls.at(-1)[1], `/api/git/log?limit=${limit}`);
    assert.equal(rows().length, n);
  }
  assert.equal(more(), undefined);
  ui.navigate("#");
  await enter(ui, "#git/log", overview, { commits: commits(7) });
  assert.equal(rows().length, 7);
  assert.equal(more(), undefined);
  ui.navigate("#");
  ui.reply(overview);
  ui.reply({ error: "读取提交历史失败：坏了" }, 400);
  ui.navigate("#git/log");
  await tick();
  assert.match(ui.text(b["git-panel"]), /读不到提交历史：读取提交历史失败：坏了/);
});

test("较早的提交仍显示相对时间（完整时间在悬停提示里），比较失败的原因显示在提交历史上方", async () => {
  const ui = page(), b = ui.boxes;
  const ago = (days) => new Date(Date.now() - days * 86400e3 - 60e3).toISOString();
  const list = [0.5 / 24, 3, 29, 30, 200, 364, 365, 800].map((d, i) => ({ hash: "h" + i, subject: "s", author: "a", time: ago(d), pushed: null }));
  await enter(ui, "#git/log", overview, { commits: list, problem: "无法判断提交是否已推送：" + payload });
  const rows = find(b["git-panel"], (n) => n.className === "git-commit");
  assert.deepEqual(rows.map((r) => ui.text(r.children[3])),
    ["31 分钟前", "3 天前", "29 天前", "1 个月前", "6 个月前", "12 个月前", "1 年前", "2 年前"]);
  assert.deepEqual(rows.map((r) => r.children[3].title), list.map((c) => c.time));
  const first = b["git-panel"].children[0];
  assert.equal(ui.text(first), "无法判断提交是否已推送：" + payload);
  assert.equal(first.className, "err");
  assert.deepEqual(tags(b["git-panel"], "IMG"), []);
  ui.navigate("#");
  await enter(ui, "#git/log", overview, { commits: list.slice(0, 1), problem: null });  // 比较恢复后提示消失
  assert.doesNotMatch(ui.text(b["git-panel"]), /无法判断/);
});

test("配置与规则只读：没有输入或开关控件，未设置的用户信息给出提示", async () => {
  const ui = page(), b = ui.boxes;
  const view = html.match(/<main class="center" id="git-view"[\s\S]*?<\/main>/)[0];
  assert.doesNotMatch(view, /<(input|textarea|select)\b|role="switch"/);
  await enter(ui, "#git/config", { ...overview, auth: "ssh" });
  const text = ui.text(b["git-panel"]);
  for (const s of ["SSH（不弹密码框）", "未设置，请在命令行 git config 设置", "当前分支main", "提交和推送只能由你点按钮",
                   "提交前核对评审时的工作区指纹", "保留 pre-commit 钩子（gitleaks）", "推送不带 --force、不推标签", "Agent 不能提交或推送"]) {
    assert.ok(text.includes(s), s);
  }
  for (const hash of ["#git", "#git/review", "#git/log", "#git/config"]) {
    ui.navigate(hash);
    const controls = find(b["git-panel"], (n) => ["INPUT", "TEXTAREA", "SELECT"].includes(n.tagName)
      || n.role === "switch" || n["aria-checked"] != null || n.type === "checkbox");
    assert.deepEqual(controls, [], hash);
    assert.deepEqual(tags(b["git-nav"], "INPUT", "TEXTAREA", "SELECT"), []);
  }
  ui.navigate("#git/config");
  const buttons = tags(b["git-panel"], "BUTTON");
  assert.deepEqual(buttons, []);
});

test("变更审查列出待人工确认的任务并链接到 #review，没有时显示提示", async () => {
  const ui = page(), b = ui.boxes;
  await enter(ui, "#git/review");
  let links = tags(b["git-panel"], "A");
  assert.deepEqual(links.map((a) => [a.href, ui.text(a)]), [["#review/T-007", "T-007测试"]]);
  links[0].click();
  assert.equal(ui.location.hash, "#review/T-007");
  assert.ok(!b["review-view"].hidden && b["git-view"].hidden);
  ui.show("doing");
  await enter(ui, "#git/review");
  assert.equal(ui.text(b["git-panel"]), "当前没有待审查的改动");
  const t = (id, title) => ({ id, key: `T-00${id}`, title, status: "approve" });
  ui.renderState({ project_name: "cgm", tasks: [t(8, payload), t(9, "二")] });
  links = tags(b["git-panel"], "A");
  assert.deepEqual(links.map((a) => a.href), ["#review/T-008", "#review/T-009"]);
  assert.equal(ui.text(links[0]), "T-008" + payload);
});

test("接口数据一律按纯文本显示", async () => {
  const ui = page(), b = ui.boxes;
  await enter(ui, "#git", { ...overview, problems: [payload] });
  for (const hash of ["#git", "#git/log", "#git/config"]) {
    ui.navigate(hash);
    assert.ok(ui.text(b["git-panel"]).includes(payload), hash);
    assert.deepEqual(tags(b["git-panel"], "IMG"), [], hash);
  }
  ui.navigate("#");
  ui.reply({ error: payload }, 400);
  ui.reply({ commits: [] });
  ui.navigate("#git");
  await tick();
  assert.equal(ui.text(b["git-panel"]), "读不到仓库概览：" + payload);
  assert.deepEqual(tags(b["git-panel"], "IMG"), []);
});

// ---------- V6 仓库概览（T-078） ----------

const has = (node, name) => find(node, (n) => String(n.className || "").split(" ").includes(name));
const status = { branch: "main", remote: "origin", upstream: "main", ahead: 2, behind: 0, problem: null };
const NO_CMP = "本地没有 origin/main 的远程跟踪分支，无法比较，请在命令行处理";
// flags 从新到旧：1 已推送，0 未推送，null 判断不了
const history = (flags) => flags.map((p, i) => ({ hash: "c" + i, subject: "提交" + i, author: "a", time: hoursAgo(i + 1), pushed: p == null ? null : !!p }));
async function show(push, flags, more = {}) {  // 打开仓库概览：push 是 /api/push/status，flags 是 /api/git/log；概览里的数和推送状态一致
  const ui = page();
  ui.show("approve", null, push);
  const o = { ...overview, ...push, problems: String(push?.problem || "").split("；").filter((p) => p && p !== "没有要推送的提交"), ...more.overview };
  await enter(ui, "#git", o, { commits: flags && history(flags), problem: more.problem });
  const panel = ui.boxes["git-panel"], lines = () => has(panel, "gline").map(ui.text);
  const lists = () => tags(panel, "OL").map((ol) => Array.from(ol.children, (li) => ui.text(has(li, "subject")[0])));
  return { ...ui, panel, lines, lists, bar: () => Array.from(ui.boxes["git-push-text"].children, ui.text), button: ui.boxes["git-push"] };
}
const names = (from, to) => Array.from({ length: to - from }, (_, i) => "提交" + (from + i));

test("分界线：一部分待推送时分成两组，条数取自推送状态，只列最近 12 条", async () => {
  const ui = await show(status, [0, 0, ...Array(18).fill(1)]);
  assert.deepEqual(ui.lines(), ["待推送 2 个", "以下已在 origin/main"]);
  assert.deepEqual(ui.lists(), [names(0, 2), names(2, 12)]);
  assert.deepEqual(has(ui.panel, "gline").map((n) => n.className), ["gline", "gline cut"]);  // 只有真正的分界处画线
  assert.deepEqual(has(ui.panel, "up").length, 2);
  assert.deepEqual(ui.bar(), ["2 个提交等你推送", "从 main 推到 origin/main，按本地记录远程没有新提交。先看提交和文件，再确认"]);
  assert.ok(!ui.button.disabled);
  // 合并进来的旧提交和新提交交错时，按每条自己的标记分组，不按位置切
  assert.deepEqual((await show(status, [0, 1, 0, 1])).lists(), [["提交0", "提交2"], ["提交1", "提交3"]]);
});

test("分界线：全部待推送时没有「已在」一组，超过 12 条写明只列了一部分", async () => {
  const few = await show({ ...status, ahead: 3 }, [0, 0, 0]);
  assert.deepEqual([few.lines(), few.lists()], [["待推送 3 个"], [names(0, 3)]]);
  const many = await show({ ...status, ahead: 30 }, Array(20).fill(0));
  assert.deepEqual([many.lines(), many.lists()], [["待推送 30 个，这里列出最近的 12 个"], [names(0, 12)]]);
  assert.equal(many.bar()[0], "30 个提交等你推送");
});

test("分界线：全部已推送时只有「以下已在 origin/main」，推送停用", async () => {
  const ui = await show({ ...status, ahead: 0, problem: "没有要推送的提交" }, Array(20).fill(1));
  assert.deepEqual([ui.lines(), ui.lists()], [["以下已在 origin/main"], [names(0, 12)]]);
  assert.deepEqual(ui.bar(), ["没有待推送的提交", "main 和 origin/main 一致（按本地记录）"]);
  assert.ok(ui.button.disabled);
  assert.equal(ui.text(has(ui.panel, "git-notes")[0]), "");  // 没有待推送是正常状态，不算问题
});

test("分界线：无法比较和没有上游时不分界、不写数字，说明原因", async () => {
  const none = await show({ ...status, ahead: 0, problem: NO_CMP }, Array(3).fill(null), { problem: "无法判断提交是否已推送：坏了" });
  assert.deepEqual([none.lines(), none.lists()], [["没法和上游比较，分不出哪些已经推送"], [names(0, 3)]]);
  assert.match(none.text(none.panel), /无法判断提交是否已推送：坏了/);
  assert.deepEqual(none.bar(), ["没法和 origin/main 比较，不知道有几个提交待推送", NO_CMP]);
  assert.match(none.text(none.panel), /—待推送提交/);
  const problem = "分支 dev 没有设置上游远程分支（branch.dev.remote / branch.dev.merge），请在命令行设置";
  const lone = await show({ branch: "dev", remote: null, upstream: null, ahead: 0, behind: 0, problem }, Array(3).fill(null));
  assert.deepEqual(lone.lines(), ["没有上游分支，分不出哪些已经推送"]);
  assert.deepEqual(lone.bar(), ["没有上游分支，不能推送", problem]);
  const detached = await show({ branch: null, remote: null, upstream: null, ahead: 0, behind: 0, problem: "当前不在任何分支上" }, [null]);
  assert.equal(detached.bar()[0], "当前不在任何分支上，不能推送");
  for (const ui of [none, lone, detached]) {
    assert.ok(ui.button.disabled);
    assert.equal(has(ui.panel, "cut").length + has(ui.panel, "up").length, 0);
  }
});

test("推送状态和提交历史对不上时不硬分界；进入时发现推送状态是旧的就重新读一次，之后不循环", async () => {
  for (const [ahead, flags] of [[2, [0, 0, 0, 1]], [0, [0, 1]], [2, [1, 1]], [3, [0, 0, 1]]]) {
    const ui = await show({ ...status, ahead }, flags);
    assert.match(ui.lines()[0], /对不上/, JSON.stringify([ahead, flags]));
    assert.equal(has(ui.panel, "cut").length, 0);
    assert.equal(ui.refreshes(), 0);  // 概览和推送状态一致：不额外重读
  }
  const old = await show(status, [0, 0, 0, 1], { overview: { ahead: 3 } });
  assert.equal(old.refreshes(), 1);
  old.reply({ ...overview, ahead: 4 });
  old.reply({ commits: history([0, 0, 0, 0, 1]) });
  await old.run("loadGit(G.limit)");
  assert.equal(old.refreshes(), 1);
});

test("远程有新提交、读取失败都有对应显示", async () => {
  const problem = "按本地记录，origin/main 有 1 个本地没有的提交，请先在命令行拉取并合并";
  const behind = await show({ ...status, behind: 1, problem }, [0, 0, 1]);
  assert.match(behind.text(has(behind.panel, "git-notes")[0]), /^落后上游 1 个提交。远程有新提交，请先在命令行拉取$/);
  assert.deepEqual(behind.bar(), ["远程有新提交，暂时不能推送", "本地另有 2 个提交待推送；" + problem]);
  assert.ok(behind.button.disabled && behind.button.title === problem);
  assert.deepEqual(behind.lines(), ["待推送 2 个", "以下已在 origin/main"]);

  const lost = await show(null, [0, 1]);  // 读不到推送状态：分界只看提交历史自己的标记，推送停用
  lost.run('ERR.push = "看板忙"; render()');
  assert.deepEqual(lost.bar(), ["读不到推送状态", "看板忙"]);
  assert.ok(lost.button.disabled);
  assert.deepEqual(lost.lines(), ["待推送 1 个", "以下已在 origin/main"]);

  const ui = page();
  ui.reply(overview);
  ui.reply({ error: "坏了" }, 400);
  ui.navigate("#git");
  await tick();
  assert.match(ui.text(ui.boxes["git-panel"]), /^读不到提交历史：坏了工作区/);
});

test("提交说明末尾的任务号可以点开详情，看板里没有的任务号照原文显示；推送条在最上面、右侧是仓库信息", async () => {
  const ui = page(), b = ui.boxes, panel = b["git-panel"];
  ui.show("approve", null, status);
  const commits = history([0, 0, 1]);
  commits[0].subject = "feat: 审查页 (T-007)";
  commits[1].subject = "feat: 别处的任务 (T-999)";
  await enter(ui, "#git", { ...overview, ...status }, { commits });
  assert.deepEqual(has(panel, "subject").map(ui.text), ["feat: 审查页", "feat: 别处的任务 (T-999)", "提交2"]);
  const links = tags(panel, "BUTTON");
  assert.deepEqual(links.map(ui.text), ["T-007"]);
  ui.reply({ task: { ...ui.task, status: "approve" }, notes: [], events: [], packet: "" });
  await links[0].click();
  assert.equal(ui.calls.at(-1)[1], "/api/tasks/7");
  assert.ok(b.detail.open);
  const css = styles(html);
  assert.match(css, /#git-layout\.overview > #git-actions \{ grid-area: 2 \/ 1; \}/);
  assert.match(css, /#git-layout\.overview \.recent \{ grid-area: 3 \/ 1; \}/);
  assert.match(css, /#git-layout\.overview \.git-side \{ grid-area: 2 \/ 2 \/ 4 \/ 3; \}/);
  assert.match(b["git-layout"].className, /overview/);
  ui.navigate("#git/log");
  assert.doesNotMatch(b["git-layout"].className, /overview/);
});

test("功能对照表 I 开头的功能都还在", () => {
  const rows = {
    I01: /const GIT_TABS = \[\["overview", "仓库概览"\], \["review", "变更审查"\], \["log", "提交历史"\], \["config", "配置与规则"\]\]/, I02: /put\(\$\("git-head"\)/, I03: /\["remote \/ upstream", /, I04: /\["远程地址", /, I05: /\["连接方式", /,
    I06: /"当前分支"\), cell\(o\.dirty, "待提交文件"\), cell\([^)]*"待推送提交"\)/, I07: /远程有新提交，请先在命令行拉取/, I08: /class: "git-notes"/, I09: /id="git-push" disabled>推送</, I10: /其他项目在各自的看板里管理/, I11: /当前没有待审查的改动/,
    I12: /function gitLog\(/, I13: /"未知"[^\n]*"已推送"[^\n]*"未推送"/, I14: /再显示 \$\{GIT_PAGE\} 条/, I15: /仓库配置（只读）/, I16: /固定规则（始终生效）/, I17: /id="push-target"[\s\S]*id="push-url"/, I18: /id="push-vis"/,
    I19: /id="push-commits"[\s\S]*id="push-files"/, I20: /id="push-problems"/, I21: /id="push-confirm"[\s\S]*id="push-public"/,
  };
  for (const [id, re] of Object.entries(rows)) assert.match(html, re, id);
});
