// node --test tests/test_v5_health.js
// T-102 设置页「体检」：没做过、进行中、通过、不通过、待清理五种状态，以及按钮、报错和旧版本提示。
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { page } = require("./v5_dom");

const COMMIT = "0123456789abcdef0123456789abcdef01234567", AT = "2026-12-26T08:00:00+00:00";
const PATH = "F:\\CGM-wt\\_check", MARKUP = "<img src=x onerror=alert(1)>";
const state = { project_name: "cgm", project: "F:\\CGM", tasks: [], agents: [] };
const auto = { enabled: false, owner: true, daily_runs: 12, runs: 0, max_rounds: 3, dir: "D:\\data\\auto-runs\\cgm", tasks: {}, running: null };
const result = (more) => ({ state: "pass", commit: COMMIT, at: AT, seconds: 75.2, code: 0, passed: 120, failed: 0, names: [], ignored: [], leftover: [],
  log: "check.log", reason: "", cleanup: null, ...more });
const job = { task: "体检", agent: "nexus", role: "check", round: 1, since: AT };

function all(node, tag) {
  if (typeof node === "string") return [];
  return [...(node.tagName === tag ? [node] : []), ...Array.from(node.children).flatMap((n) => all(n, tag))];
}

function open(check, more = {}, pathname) {
  const ui = page("#settings", undefined, true, undefined, pathname);
  const draw = (c, m = {}) => ui.renderState(state, { ...auto, check: { running: false, stale: false, result: null, ...c }, ...m });
  draw(check, more);
  const part = () => all(ui.boxes["settings-sections"], "DIV").find((n) => n.className === "setting-part" && ui.text(n).startsWith("体检"));
  const button = (label) => ui.buttons(part()).find((b) => ui.text(b) === label);
  return { ...ui, draw, part, button, say: () => ui.text(part()) };
}

test("没做过：在「自动流转」一节里，写明检查什么，可以开始", async () => {
  const ui = open({});
  const card = all(ui.boxes["settings-sections"], "SECTION").find((n) => ui.text(n).startsWith("自动流转"));
  assert.ok(ui.text(card).includes(ui.say()));
  assert.match(ui.say(), /换一个干净的目录，这个项目的测试还能不能通过.*已提交的版本.*上次的结果没做过/);
  assert.ok(!ui.button("开始体检").disabled && !ui.button("重试清理") && !ui.button("立即停止"));
  ui.reply({});
  await ui.button("开始体检").click();
  assert.deepEqual(ui.calls, [["POST", "/api/auto/check", {}]]);
  assert.equal(ui.boxes.toast.textContent, "已开始体检");
  assert.equal(ui.refreshes(), 1);
});

test("进行中：不能再点开始，可以立即停止；右栏写体检和它的日志，不当成任务", () => {
  const pending = result({ state: "running", commit: null, passed: null, seconds: null, log: null, cleanup: { path: PATH, reason: "还没清理" } });
  const ui = open({ running: true, result: pending }, { running: job });
  assert.match(ui.say(), /状态进行中，.*开始/);
  assert.ok(ui.button("开始体检").disabled && !ui.button("重试清理"));
  assert.doesNotMatch(ui.say(), /待清理|上次的结果/);
  ui.button("立即停止").click();
  assert.ok(ui.boxes["stop-dialog"].open);
  assert.equal(ui.text(ui.boxes["run-job"]), "RelayTern · 体检");
  assert.equal(ui.boxes["run-log"].href, "/api/auto/check/log");
  assert.equal(ui.boxes["clock-label"].textContent, "体检已运行");
});

test("子项目页面里，体检和重试清理的请求都带 /p/<名称> 前缀", async () => {
  for (const [label, check, path] of [["开始体检", {}, "/p/demo/api/auto/check"],
    ["重试清理", { result: result({ cleanup: { path: PATH, reason: "占用" } }) }, "/p/demo/api/auto/check/clean"]]) {
    const ui = open(check, {}, "/p/demo/");
    ui.reply({});
    await ui.button(label).click();
    assert.deepEqual(ui.calls, [["POST", path, {}]]);
  }
});

test("通过：写数量、提交号、用时和日志；HEAD 变了标明是旧版本；留下的文件列出来", () => {
  const ui = open({ result: result() });
  assert.match(ui.say(), /通过 · 120 个通过.*提交 0123456789ab · .*用时 1 分 15 秒看日志/);
  assert.doesNotMatch(ui.say(), /不通过|旧版本|待清理|被忽略|测试留下/);
  assert.equal(all(ui.part(), "A")[0].href, "/api/auto/check/log");
  ui.draw({ stale: true, result: result({ leftover: ["未跟踪 out/a.txt"] }) });
  assert.match(ui.say(), /这是旧版本的结果/);
  assert.match(ui.say(), /测试留下的文件未跟踪 out\/a\.txt.*目录会因此清不掉/);
  assert.equal(all(open({ result: result() }, {}, "/p/demo/").part(), "A")[0].href, "/p/demo/api/auto/check/log");
});

test("用了沙箱的另写沙箱里外各自的数量（T-122）", () => {
  const runs = [{ where: "inside", passed: 118, failed: 0, skipped: 1 }, { where: "outside", passed: 1, failed: 1, skipped: 0 }];
  const ui = open({ result: result({ state: "fail", code: 1, passed: 119, failed: 1, runs }) });
  assert.ok(ui.say().includes("沙箱里：118 个通过，1 个跳过；沙箱外：1 个通过，1 个失败"));
  ui.draw({ result: result() });
  assert.doesNotMatch(ui.say(), /沙箱/);
});

test("不通过：列失败的用例和主目录里被忽略的内容，都按文本显示；没测成和被停止写原因", () => {
  const ui = open({ result: result({ state: "fail", code: 1, passed: 8, failed: 1, names: ["FAILED tests/test_a.py::test_x - " + MARKUP], ignored: [".env", "local.cfg"] }) });
  assert.match(ui.say(), /不通过 · 8 个通过，1 个失败/);
  assert.ok(ui.say().includes("失败的用例FAILED tests/test_a.py::test_x - " + MARKUP));
  assert.match(ui.say(), /主目录里被忽略的内容\.envlocal\.cfg测试可能依赖它们/);
  assert.equal(all(ui.part(), "IMG").length, 0);
  ui.draw({ result: result({ state: "error", passed: null, failed: null, reason: "全量测试超时：超过 1200 秒没有完成" }) });
  assert.match(ui.say(), /不通过 · 没有测成全量测试超时/);
  ui.draw({ result: result({ state: "stopped", commit: null, seconds: null, log: null, passed: null, reason: "体检被立即停止" }) });
  assert.match(ui.say(), /没有结果体检被立即停止/);
  assert.doesNotMatch(ui.say(), /null|undefined|提交 0|看日志|不通过/);
});

test("待清理：写位置和原因，不能再次体检，点重试清理；还没清掉和报错都写明", async () => {
  const left = { path: PATH, reason: "多半是有文件或目录被占用" }, ui = open({ result: result({ cleanup: left }) });
  assert.ok(ui.say().includes("待清理" + PATH + left.reason) && ui.button("开始体检").disabled);
  assert.match(ui.say(), /通过 · 120 个通过.*先清理上次的体检目录|先清理上次的体检目录.*通过 · 120 个通过/);
  ui.reply({ running: false, stale: false, result: result({ cleanup: left }) });
  await ui.button("重试清理").click();
  assert.equal(ui.boxes.toast.textContent, "还没有清掉，原因已更新");
  ui.reply({ running: false, stale: false, result: result() });
  await ui.button("重试清理").click();
  assert.equal(ui.boxes.toast.textContent, "已清理体检目录");
  ui.reply({ error: "正在清理体检目录" }, 400);
  await ui.button("重试清理").click();
  assert.match(ui.say(), /体检：正在清理体检目录/);
  assert.deepEqual(ui.calls, Array(3).fill(["POST", "/api/auto/check/clean", {}]));
});

test("不能开始时写原因：别的调用正在运行、另一个看板实例在负责；后台拒绝的原因显示在这一块；旧接口没有这一项就不显示", async () => {
  const busy = open({}, { running: { ...job, role: "review", agent: "codex", task: "T-001" } });
  assert.ok(busy.button("开始体检").disabled && /正在运行，结束后才能体检/.test(busy.say()));
  const other = open({}, { owner: false });
  assert.ok(other.button("开始体检").disabled && /另一个看板实例在负责/.test(other.say()));
  const none = open({}, { halt: "未配置自动流转" });
  assert.match(none.say(), /还没有配置自动流转/);
  none.reply({ error: "没有配置 [tests]，不能体检" }, 400);
  await none.button("开始体检").click();
  assert.match(none.say(), /体检：没有配置 \[tests\]，不能体检/);
  assert.equal(open(null, { check: undefined }).part(), undefined);
});
