// node --test tests/test_v5_actions.js
// 复用 FAKE_DOM，只模拟 fetch 和剪贴板，不启动看板，不执行 Git 操作。
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { html, instruction, page } = require("./v5_dom");

test("七种状态各有哪些按钮，会中断进度的单独一区，复制的指令含项目名及缺省服务名", async () => {
  const { task, show, buttons, click, text, copied, boxes } = page();
  const danger = ["释放", "打回", "阻塞"];
  for (const [status, own] of Object.entries({ todo: ["阻塞"], doing: ["释放", "阻塞"], review: ["阻塞"], reviewing: ["释放", "阻塞"],
    approve: ["提交并完成", "完成", "打回", "阻塞"], blocked: ["解除阻塞"], done: [] })) {
    show(status);
    const ref = ["查看交接包", "复制指令", ...own];
    assert.deepEqual(buttons().map(text).sort(), ref.slice().sort(), status);  // 一个不多、一个不少
    const zones = Array.from(boxes["task-actions"].children).filter((n) => n.className === "risky");
    const risky = zones.flatMap((n) => buttons(n));
    assert.deepEqual(risky.map(text), danger.filter((label) => ref.includes(label)), status);
    assert.equal(zones.length, risky.length ? 1 : 0, status);
    for (const b of buttons()) assert.equal(/\bdanger\b/.test(b.className), risky.includes(b), `${status} ${text(b)}`);
    if (zones.length) {
      assert.match(text(zones[0]), /^会中断进度/);
      assert.equal(Array.from(boxes["task-actions"].children).at(-1), zones[0]);  // 排在最后，和普通操作隔开
    }
  }
  assert.match(html, /\.risky \{[^}]*border-top: 1px dashed/);
  for (const [project, service] of [["cgm", "nexus-cgm_nexus"], ["", "nexus_nexus"]]) {
    show("doing", null, null, project);
    await click("复制指令");
    assert.equal(copied.pop(), instruction(task.key, service));
  }
});

test("暂停的在途任务或待领取任务可继续，失败显示原因，成功提示并刷新", async () => {
  const { boxes, reply, calls, click, show, refreshes } = page();
  const auto = { tasks: { "T-007": { paused: "已达上限", rounds: 3 }, "T-006": { paused: "旧原因", done: true } } };
  show("review", auto);
  assert.match(boxes["task-actions"].textContent, /已达上限/);
  assert.doesNotMatch(boxes["task-actions"].textContent, /旧原因/);
  reply({ detail: "正在执行" }, 400);
  await click("继续");
  assert.match(boxes["task-error"].textContent, /正在执行/);
  show(null, auto);
  reply();
  await click("继续");
  assert.deepEqual(calls, Array(2).fill(["POST", "/api/auto/tasks/T-007/resume", {}]));
  assert.equal(refreshes(), 1);
  assert.match(boxes.toast.textContent, /已解除暂停/);
});

const mismatch = { detail: "不一致", mismatch: [{ path: "x.js", reason: "文件变化" }, { reason: "其他" }], more: 2 };
const commit = { message: "初始", task_md: true, files: [{ path: "x.js", status: "M" }], problems: [] };

test("提交预览、禁用条件、失败保留输入和 409 转核对", async () => {
  const { boxes: b, calls, click, reply, refreshes } = page();
  const ok = b["commit-ok"], tests = b["commit-tests"], msg = b["commit-msg"];
  reply({ ...commit, problems: ["暂存区有内容"] });
  await click("提交并完成");
  assert.match(b["commit-problems"].textContent, /暂存区/);
  tests.check();
  assert.ok(ok.disabled);
  b["commit-dialog"].escape();
  reply(commit);
  await click("提交并完成");
  assert.deepEqual(calls.at(-1), ["GET", "/api/tasks/7/commit-preview", undefined]);
  assert.match(b["commit-files"].textContent, /M\s+x.js/);
  assert.match(b["commit-md"].textContent, /T-007.md/);
  assert.equal(msg.value, "初始");
  assert.ok(ok.disabled && !tests.checked);
  tests.check();
  msg.value = "  ";
  msg.oninput();
  assert.ok(ok.disabled);
  msg.value = "改过的说明";
  msg.oninput();
  assert.ok(!ok.disabled);
  reply({ detail: "钩子拒绝" }, 400);
  await ok.click();
  assert.deepEqual(calls.at(-1), ["POST", "/api/tasks/7/commit", { message: "改过的说明", tests_confirmed: true }]);
  assert.ok(b["commit-dialog"].open && !ok.disabled);
  assert.match(b["commit-error"].textContent, /钩子拒绝/);
  reply(mismatch, 409);
  await ok.click();
  assert.ok(!b["commit-dialog"].open && b["force-dialog"].open);
  assert.match(b["force-list"].textContent, /x.js：文件变化/);
  assert.equal(refreshes(), 1);
});

test("提交成功只请求一次，等待时不能取消或重复提交", async () => {
  const { boxes: b, calls, click, reply, refreshes } = page();
  reply(commit);
  await click("提交并完成");
  b["commit-tests"].check();
  reply({ commit: "1234567890" });
  const pending = b["commit-ok"].click();
  b["commit-dialog"].escape();
  b["commit-ok"].click();
  assert.ok(b["commit-dialog"].open);
  await pending;
  assert.equal(calls.length, 2);
  assert.ok(!b["commit-dialog"].open);
  assert.equal(b.toast.textContent, "已提交 1234567 并完成（已核对）");
  assert.equal(refreshes(), 1);
});

test("完成核对不一致，取消和 Esc 不发请求，仍然完成带 force，失败留在原处", async () => {
  const { boxes: b, calls, click, reply, refreshes } = page();
  for (const cancel of [() => b["force-cancel"].click(), () => b["force-dialog"].escape()]) {
    reply(mismatch, 409);
    await click("完成");
    assert.deepEqual(calls.at(-1), ["POST", "/api/tasks/7/done", { reason: null }]);
    assert.match(b["force-list"].textContent, /x.js：文件变化（整体）：其他/);
    assert.match(b["force-more"].textContent, /2/);
    const count = calls.length;
    cancel();
    assert.equal(calls.length, count);
    assert.ok(!b["force-dialog"].open);
  }
  reply(mismatch, 409);
  await click("完成");
  reply({ error: "工作区有改动" }, 400);
  await b["force-ok"].click();
  assert.ok(b["force-dialog"].open);
  assert.match(b["force-error"].textContent, /工作区有改动/);
  reply();
  await b["force-ok"].click();
  assert.deepEqual(calls.at(-1), ["POST", "/api/tasks/7/done", { reason: null, force: true }]);
  assert.equal(refreshes(), 1);
  assert.match(b.toast.textContent, /未核对/);
});

test("推送数量、可见性、预检和预览目标，失败保留确认框", async () => {
  const { boxes: b, calls, show, push, reply, refreshes } = page();
  const btn = b["push-btn"], ok = b["push-ok"];
  for (const p of [null, { ...push, upstream: null }, { ...push, problem: "无法比较" }, { ...push, ahead: 0 }]) {
    show("approve", null, p);
    assert.ok(btn.disabled);
    assert.equal(btn.textContent, p?.ahead === 0 ? "推送 0" : "推送");
    await btn.click();
  }
  assert.equal(calls.length, 0);
  show();
  assert.equal(btn.textContent, "推送 2");
  const preview = { ...push, remote_url: "origin-url", visibility_reason: "查询结果", target: "preview-target",
    commits: [{ hash: "abcdef", subject: "修正" }], files: ["file.js"], more_commits: 1, more_files: 3, problems: [] };
  reply({ ...preview, visibility: "private", problems: ["落后上游"] });
  await btn.click();
  assert.match(b["push-problems"].textContent, /落后上游/);
  b["push-confirm"].check();
  assert.ok(ok.disabled);
  b["push-cancel"].click();
  for (const [visibility, label] of [["public", "公开"], ["unknown", "无法确认"], ["private", "私有"]]) {
    reply({ ...preview, visibility });
    await btn.click();
    assert.deepEqual(calls.at(-1), ["GET", "/api/push/preview", undefined]);
    assert.equal(b["push-vis"].textContent, label);
    assert.match(b["push-url"].textContent, /origin-url/);
    assert.match(b["push-commits"].textContent, /abcdef 修正/);
    assert.match(b["push-files"].textContent, /file.js/);
    assert.match(b["push-files-head"].textContent, /还有 3 个/);
    assert.ok(ok.disabled && !b["push-confirm"].checked && !b["push-public"].checked);
    b["push-confirm"].check();
    const extra = visibility !== "private";
    assert.equal(b["push-public-row"].hidden, !extra);
    assert.equal(ok.disabled, extra);
    if (extra) {
      assert.equal(b["push-vis-reason"].textContent, "查询结果");
      b["push-public"].check();
    }
    show("review", null, { ...push, target: "changed" });
    assert.ok(!ok.disabled);
    reply({ error: "远程拒绝" }, 400);
    await ok.click();
    assert.ok(b["push-dialog"].open);
    assert.match(b["push-error"].textContent, /远程拒绝/);
    reply({ pushed: 2, remote: "origin", upstream: "dev" });
    await ok.click();
    assert.deepEqual(calls.at(-1), ["POST", "/api/push", { confirmed: true, public_ok: extra, target: preview.target }]);
    assert.ok(!b["push-dialog"].open);
    assert.match(b.toast.textContent, /已推送 2 个提交到 origin\/dev/);
  }
  assert.equal(refreshes(), 3);
});

test("释放、阻塞、打回可取消，允许空原因，确定才发请求", async () => {
  const { boxes: b, calls, click, show, reply } = page();
  for (const [status, label, action] of [["doing", "释放", "release"], ["review", "阻塞", "block"], ["approve", "打回", "reject"]]) {
    show(status);
    const count = calls.length;
    click(label);
    b["reason-cancel"].click();
    click(label);
    b["reason-dialog"].escape();
    assert.equal(calls.length, count);
    for (const reason of ["具体原因", null]) {
      click(label);
      assert.ok(b["reason-dialog"].open);
      assert.equal(b["reason-text"].value, "");
      if (reason) b["reason-text"].value = reason;
      reply();
      await b["reason-ok"].click();
      assert.deepEqual(calls.at(-1), ["POST", "/api/tasks/7/" + action, { reason }]);
      assert.ok(!b["reason-dialog"].open);
    }
  }
});

test("任务分类里的在途和已完成任务、当前任务都在原页打开，规格、笔记和交接包按纯文本显示", async () => {
  const { task, boxes: b, click, calls, reply, location, navigate, buttons } = page();
  const payload = "<script>alert(1)</script>";
  for (const [id, hash] of [[7, "#tasks/flight"], [6, "#tasks/done"], [7, ""]]) {
    navigate(hash || "#");
    reply({ task: { ...task, id, spec: payload }, notes: [{ kind: "note", agent: "x", body: payload }], packet: payload });
    if (hash) await buttons(b["task-groups"]).find((btn) => btn.className === "task-title").click();
    else await click("查看交接包");
    assert.deepEqual(calls.at(-1), ["GET", "/api/tasks/" + id, undefined]);
    assert.ok(b.detail.open);
    assert.equal(b["d-spec"].textContent, payload);
    assert.ok(b["d-notes"].textContent.endsWith(payload));
    assert.equal(b["d-packet"].textContent, payload);
    assert.equal(location.href, "/v5" + hash);
    b["d-close"].click();
  }
  assert.equal(html.match(/href="#tasks"/g).length, 1);
});

test("预览失败在对应卡片内说明原因，不打开确认框", async () => {
  const { boxes: b, click, reply } = page();
  reply({ detail: [{ msg: "任务状态错误" }, { msg: "请刷新" }] }, 400);
  await click("提交并完成");
  assert.match(b["task-error"].textContent, /任务状态错误；请刷新/);
  assert.ok(!b["commit-dialog"].open);
  reply({ error: "读取远程地址失败" }, 400);
  const pending = b["push-btn"].click();
  assert.ok(b["push-btn"].disabled);
  await pending;
  assert.ok(!b["push-btn"].disabled && !b["push-dialog"].open);
  assert.match(b["git-error"].textContent, /读取远程地址失败/);
});

test("在途任务详情不带交接包（packet=0），打开的交接包另取完整详情，任务完成后继续更新，关闭后停止更新", async () => {
  const { task, push, boxes: b, calls, click, reply, refreshPage } = page();
  reply({ task, packet: "原文" });
  await click("查看交接包");
  const state = (current) => {
    reply({ project_name: "cgm", in_flight: current, tasks: [task] });
    reply({ tasks: {} });
    reply(push);
  };
  state({ ...task, status: "doing" });
  reply({ task, packet: null, events: [] });
  reply({ task, packet: "新内容", events: [] });
  await refreshPage();
  assert.deepEqual(calls.slice(4).map((c) => c[1]), ["/api/tasks/T-007?packet=0", "/api/tasks/7"]);
  assert.equal(b["d-packet"].textContent, "新内容");
  state(null);
  reply({ task, packet: "完成" });
  await refreshPage();
  assert.deepEqual(calls.at(-1), ["GET", "/api/tasks/7", undefined]);
  assert.equal(b["d-packet"].textContent, "完成");
  b.detail.escape();
  state(null);
  await refreshPage();
  assert.equal(calls.length, 13);
});

test("refresh() 三个接口回来就先 render()，再用 packet=0 取在途任务详情，回来后再 render() 一次", async () => {
  const { task, push, calls, reply, refreshPage, run } = page();
  const log = run(`globalThis.log = [];
    const fetch0 = fetch, render0 = render;
    fetch = (url, opts) => { log.push(url); return fetch0(url, opts); };
    render = (...a) => { log.push("render"); return render0(...a); };
    log`);
  reply({ project_name: "cgm", in_flight: { ...task, status: "doing" }, tasks: [task] });
  reply({ tasks: {} });
  reply(push);
  reply({ task, packet: null, events: [], notes: [] });
  await refreshPage();
  assert.deepEqual(Array.from(log), ["/api/state", "/api/auto/state", "/api/push/status", "render",
    "/api/tasks/T-007?packet=0", "render"]);
  assert.equal(calls.length, 4);
});
