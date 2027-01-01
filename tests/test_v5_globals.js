// node --test tests/test_v5_globals.js
// H3 全局额度：顶栏和设置页显示所有项目合计的次数和全局上限、每个 agent 在哪工作；任务卡片显示「等待 codex（正在 示例项目 T-003）」。只显示，不提供修改入口。
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { html, page } = require("./v5_dom");

function find(node, tag) {
  if (typeof node === "string") return [];
  return node.tagName === tag ? [node] : Array.from(node.children).flatMap((n) => find(n, tag));
}

const state = { project_name: "cgm", project: "D:\\cgm", tasks: [], agents: [{ name: "codex" }] };
const busy = { project: "示例项目", task: "T-003", role: "review", since: "2026-12-17T08:00:00+00:00" };
const global = { runs: 7, limit: 30, problem: "", file: "D:\\data\\limits.toml", project_runs: 2,
  agents: { claude: [], codex: [busy], agy: [] }, parallel: { on: false, problem: "" } };
const auto = { enabled: true, owner: true, daily_runs: 12, runs: 2, max_rounds: 3, dir: "D:\\data\\auto-runs\\cgm", tasks: {}, global };

function settings(a = auto) {
  const ui = page("#settings"), sections = ui.boxes["settings-sections"];
  ui.renderState(state, a);
  return { ...ui, card: find(sections, "SECTION")[2] };
}

test("顶栏显示全局计数和全局上限，悬停提示写本项目的次数", () => {
  const { boxes, text } = settings();
  const pill = boxes["pill-auto"];
  assert.equal(text(boxes["auto-state"]), "自动流转 开");
  assert.equal(text(pill), "今日 7 / 30 次");
  assert.equal(pill.title, "所有项目合计 · 本项目今日 2 次（本项目上限 12 次）");
  assert.match(text(boxes["auto-panel"]), /所有项目合计今日 7 \/ 30 次本项目今日 2 次，上限 12 次Claude空闲Codex正在 示例项目 T-003Antigravity空闲/);
});

test("没有全局信息时（旧接口）仍显示本项目的次数", () => {
  const { boxes, text } = settings({ ...auto, global: undefined });
  assert.equal(text(boxes["pill-auto"]), "今日 2 / 12 次");
  assert.equal(boxes["pill-auto"].title, "");
});

test("设置页只读显示全局上限、limits.toml 路径和每个 agent 在哪个项目工作", () => {
  const { card, text, buttons, calls } = settings();
  const t = text(card);
  assert.match(t, /今日 7 \/ 30 次/);
  assert.match(t, /所有项目每天最多调用daily_runs_total = 30由你手工编辑 D:\\data\\limits\.toml/);
  assert.match(t, /本项目今日 2 次，上限 12 次/);
  assert.match(t, /Claude：空闲Codex：正在 示例项目 T-003Antigravity：空闲/);
  assert.equal(find(card, "INPUT").length + find(card, "TEXTAREA").length, 0);  // 没有修改上限的入口
  assert.deepEqual(buttons(card).filter((b) => b.role !== "switch").map(text), ["立即停止", "复制路径", "复制路径"]);  // 受保护文件和日志目录
  assert.deepEqual(calls, []);
});

test("limits.toml 不合法时设置页写明原因，用量标成暂停色", () => {
  const problem = "D:\\data\\limits.toml 格式不对或 daily_runs_total 不合法（0）：所有项目的自动流转都不调起 CLI";
  const { card, text } = settings({ ...auto, global: { ...global, limit: null, problem } });
  assert.ok(text(card).includes(problem));
  assert.match(text(card), /今日 7 \/ ？ 次/);
  assert.ok(find(card, "SPAN").some((s) => s.className === "paused" && text(s) === "今日 7 / ？ 次"));
});

test("任务因 agent 忙在等待时卡片显示「等待 codex（正在 示例项目 T-003）」，不显示继续", () => {
  const ui = page("#tasks"), groups = ui.boxes["task-groups"];
  const tasks = [{ id: 1, key: "T-001", status: "review", title: "评审中" }, { id: 2, key: "T-002", status: "todo", title: "待做" }];
  ui.renderState({ project_name: "cgm", tasks, in_flight: tasks[0] }, { ...auto, waiting: { "T-001": { agent: "codex", held: [busy] } } });
  assert.match(ui.text(groups), /T-001评审中.*等待 codex（正在 示例项目 T-003）/);
  assert.equal(ui.text(groups).match(/等待 codex/g).length, 1);
  assert.doesNotMatch(ui.text(groups), /继续/);
  ui.renderState({ project_name: "cgm", tasks, in_flight: tasks[0] }, { ...auto, waiting: {} });
  assert.doesNotMatch(ui.text(groups), /等待 codex/);
});

test("同一个 agent 在做两个任务时，设置页、顶栏详情和任务卡的等待提示都写出两个（T-100）", () => {
  const held = [busy, { project: "CGM", task: "T-100", role: "implement" }], both = "正在 示例项目 T-003、CGM T-100";
  const { card, boxes, text } = settings({ ...auto, global: { ...global, agents: { claude: [], codex: held, agy: [] } } });
  assert.match(text(card), new RegExp(`Claude：空闲Codex：${both}Antigravity：空闲`));
  assert.ok(text(boxes["auto-panel"]).includes("Codex" + both));
  const ui = page("#tasks"), t = { id: 1, key: "T-001", status: "review", title: "评审中" };
  ui.renderState({ project_name: "cgm", tasks: [t], in_flight: t }, { ...auto, waiting: { "T-001": { agent: "codex", held } } });
  assert.ok(ui.text(ui.boxes["task-groups"]).includes(`等待 codex（${both}）`));
});

test("设置页的并行开关：写明额度用得更快和按关闭处理的原因，点一下只提交相反的值（T-100）", async () => {
  const NAME = "允许同一个 AI 同时做两个项目", problem = "D:\\data\\agent-parallel.json 内容不对，按关闭处理";
  for (const on of [false, true]) {
    const ui = settings({ ...auto, global: { ...global, parallel: { on, problem: on ? "" : problem } } });
    const sw = ui.buttons(ui.card).find((b) => b["aria-label"] === NAME);
    assert.equal(sw["aria-checked"], String(on));
    assert.match(ui.text(ui.card), new RegExp(NAME + "打开后额度会用得更快"));
    assert.equal(ui.text(ui.card).includes(problem), !on);
    await sw.click();
    assert.deepEqual(ui.calls, [["POST", "/api/auto/parallel", { on: !on }]]);
  }
  const failed = settings();
  failed.reply({ error: "开关没有保存" }, 400);
  await failed.buttons(failed.card).find((b) => b["aria-label"] === NAME).click();
  assert.ok(failed.text(failed.card).includes("开关没有保存"));
});

test("页面不写死全局上限，也不请求修改上限或限流的接口", () => {
  assert.doesNotMatch(html, /daily_runs_total = 50|\/api\/auto\/limits|limits\.toml"/);
});
