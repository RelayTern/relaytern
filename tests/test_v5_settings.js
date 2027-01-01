// node --test tests/test_v5_settings.js
"use strict";
const assert = require("node:assert/strict");
const { test } = require("node:test");
const { html, page } = require("./v5_dom");

function find(node, tag) {
  if (typeof node === "string") return [];
  return node.tagName === tag ? [node] : Array.from(node.children).flatMap((child) => find(child, tag));
}

const state = { project_name: "demo", project: "D:\\demo", tasks: [], agents: [{ name: "codex" }] };
const auto = { enabled: false, owner: true, daily_runs: 27, runs: 0, max_rounds: 4, dir: "D:\\data\\runs\\" };
const markup = "<img src=x onerror=alert(1)><script>1</script>";

function settings() {
  const ui = page("#settings"), sections = ui.boxes["settings-sections"];
  ui.renderState(state, auto);
  const button = (label) => ui.buttons(sections).find((b) => ui.text(b) === label);
  return { ...ui, sections, button, cards: find(sections, "SECTION") };
}

test("齿轮、刷新、后退和分类导航保留群聊与当前视图地址", () => {
  const { boxes: b, location, navigate, buttons, text } = page("#tasks");
  b["tab-settings"].click();
  assert.equal(location.href, "/v5#settings");
  for (const boxes of [b, page(location.hash).boxes]) {
    assert.equal(boxes["settings-view"].hidden, false);
    assert.equal(boxes["tab-settings"]["aria-current"], "page");
    for (const id of ["workbench", "task-view", "execution"]) assert.equal(boxes[id].hidden, true);
    for (const id of ["tab-workbench", "tab-tasks"]) {
      assert.equal(boxes[id]["aria-current"], "false");
    }
  }
  const nav = buttons(b["settings-nav"]), cards = find(b["settings-sections"], "SECTION");
  assert.deepEqual(nav.map(text), ["常规", "外观", "自动流转", "模型与供应商", "GitHub 提醒", "桌面通知", "项目", "安全", "登录", "专用密钥", "关于"]);
  let scrolled;
  cards.forEach((card) => { card.scrollIntoView = () => { scrolled = card; }; });
  nav.forEach((btn, i) => {
    btn.click();
    assert.equal(scrolled, cards[i]);
    assert.equal(btn["aria-current"], "location");
    assert.equal(location.hash, "#settings");
  });
  navigate("#tasks");
  assert.ok(b["settings-view"].hidden && !b["task-view"].hidden && b.execution.hidden);
  assert.equal(b["tab-settings"]["aria-current"], "false");
  b["tab-workbench"].click();
  assert.equal(b.workbench.children[0], b.chat);
  assert.ok(!b.workbench.hidden && !b.execution.hidden);
});

test("关于一节写产品名和版本，没有旧版看板入口（T-125 已删除 /classic）", () => {
  const { cards, text } = settings();
  const about = cards.find((card) => text(card).startsWith("关于"));
  assert.match(text(about), /多模型协同开发平台.*0.1 测试版 · 本地运行/);
  assert.doesNotMatch(text(about), /旧版|classic/);
  assert.deepEqual(find(about, "A"), []);
});

test("开关和立即停止直接 POST {}，失败刷新后仍显示原因", async () => {
  const { renderState, calls, reply, button, cards, text, boxes, refreshes } = settings();
  const toggle = () => find(cards[2], "BUTTON").find((b) => b.role === "switch");
  reply({ error: "受保护路径有改动 " + markup }, 409);
  await toggle().click();
  renderState(state, auto);
  assert.ok(text(cards[2]).includes("自动流转：受保护路径有改动 " + markup));
  assert.deepEqual(calls, [["POST", "/api/auto/on", {}]]);
  for (const [enabled, press, path, done] of [
    [false, toggle, "/api/auto/on", "已开启自动流转"],
    [true, toggle, "/api/auto/off", "已关闭自动流转（正在运行的调用会跑完）"],
    [true, () => button("立即停止"), "/api/auto/stop", "已立即停止"],
  ]) {
    renderState(state, { ...auto, enabled });
    assert.equal(toggle()["aria-checked"], String(enabled));
    reply();
    await press().click();
    if (path.endsWith("/stop")) await boxes["stop-ok"].click();
    assert.deepEqual(calls.at(-1), ["POST", path, {}]);
    assert.equal(boxes.toast.textContent, done);
    assert.doesNotMatch(text(cards[2]), /受保护路径有改动/);
  }
  assert.equal(refreshes(), 4);
});

test("标记限流保留编辑内容，错误可重试，保存和清空发送原值或 null", async () => {
  const { cards, button, renderState, reply, calls, boxes, text, refreshes } = settings();
  const quota = cards[3], [until, memo] = find(quota, "INPUT");
  const later = new Date(Date.now() + 3600000).toISOString();
  assert.match(text(quota), /Codex.*正常/);
  button("标记限流").click();
  assert.equal(button("标记限流")["aria-expanded"], "true");
  assert.ok(button("清空").hidden);
  until.value = later;
  memo.value = " " + markup;
  renderState(state, auto);
  assert.equal(find(quota, "INPUT")[0], until);
  reply({ detail: [{ msg: "时间错误" }] }, 422);
  await button("保存").click();
  assert.match(text(quota), /保存 codex 失败：时间错误/);
  assert.equal(refreshes(), 0);
  assert.equal(memo.value, " " + markup);
  reply();
  await button("保存").click();
  const values = { limited_until: later, memo: " " + markup };
  assert.deepEqual(calls, Array(2).fill(["POST", "/api/agents/codex", values]));
  assert.equal(boxes.toast.textContent, "已保存 Codex");
  assert.equal(button("标记限流")["aria-expanded"], "false");
  renderState({ ...state, agents: [{ name: "codex", ...values }] }, auto);
  assert.match(text(quota), /限流至 /);
  button("标记限流").click();
  assert.ok(!button("清空").hidden);
  assert.equal(until.value, later);
  reply();
  await button("清空").click();
  assert.deepEqual(calls.at(-1), ["POST", "/api/agents/codex", { limited_until: null, memo: null }]);
  renderState(state, auto);
  button("标记限流").click();
  memo.value = "仅备注";
  reply();
  await button("保存").click();
  assert.deepEqual(calls.at(-1), ["POST", "/api/agents/codex", { limited_until: null, memo: "仅备注" }]);
  assert.equal(refreshes(), 3);
});

test("只复制受保护文件相对路径和接入命令，不提交请求", async () => {
  const { cards, buttons, text, copied, calls, button, sections } = settings();
  for (const card of cards.slice(2, 5)) {
    assert.match(text(card), /受保护文件/);
    await buttons(card).find((b) => text(b) === "复制路径").click();
  }
  await button("复制命令").click();
  assert.deepEqual(copied, [".nexus/auto.toml", ".nexus/chat.toml", ".nexus/notify.toml", "python -m nexus.tools.attach <项目路径>"]);
  assert.equal(find(sections, "INPUT").length, 3);  // 限流的两个，专用密钥的名字（T-135）
  assert.ok(!button("浅色 Light").disabled);
  assert.deepEqual(calls, []);
});

test("不是总入口时工作根目录只读（在总入口上修改见 test_v5_attach.js），刷新显示手工编辑后的值和完整配置路径", () => {
  const { cards, renderState, button, calls, text } = settings();
  const project = cards[6], file = "D:\\共享数据\\work-root.json";
  for (const root of ["D:\\项目", "/new", ""]) {
    renderState({ ...state, work_root: root, work_root_file: file }, auto);
    assert.ok(text(project).includes("允许的工作根目录" + (root || "未配置，群聊里不能新建项目")));
    assert.ok(text(project).includes(file));
    assert.match(text(project), /由你手工编辑这个文件/);
    assert.equal(find(project, "INPUT").length, 0);
    assert.equal(button("保存目录"), undefined);
  }
  assert.doesNotMatch(html, /\/api\/settings\/work-root/);
  assert.deepEqual(calls, []);
});

test("端口、目录和配置用实际值，缺项指向配置文件，不写死示例", () => {
  const { cards, location, renderState, text, sections, boxes } = settings();
  location.port = "9182";
  renderState(state, auto, { branch: "feature/x" });
  assert.match(text(cards[0]), /看板端口9182数据目录D:\\data环境检查/);
  assert.match(text(cards[1]), /^外观.*颜色主题.*浅色 Light.*深色 Dark.*跟随系统/);
  assert.match(text(cards[2]), /今日 0 \/ 27 次.*daily_runs = 27.*max_rounds = 4/);
  assert.equal(text(cards[2]).match(/见 \.nexus\/auto\.toml/g).length, 2);
  assert.match(text(cards[3]), /见 \.nexus\/chat\.toml/);
  assert.match(text(cards[6]), /demoD:\\demo/);
  assert.match(text(cards[7]), /^安全.*防线状态、固定规则、已确认决策和安全事件都在安全页.*打开安全页$/);  // T-049：规则搬到安全页
  const open = find(cards[7], "A");
  assert.deepEqual(open.map((a) => [a.href, text(a)]), [["#security", "打开安全页"]]);
  assert.match(text(cards[10]), /0.1 测试版 · 本地运行.*feature\/x/);
  renderState(state, { enabled: false, dir: "/other/logs" });
  assert.match(text(cards[0]), /数据目录\/other环境检查/);
  renderState(state, { enabled: false });
  assert.ok(!find(cards[0], "SPAN").some((label) => text(label) === "数据目录"));
  assert.equal(text(cards[2]).match(/见 \.nexus\/auto\.toml/g).length, 4);
  assert.doesNotMatch(text(sections) + text(boxes["pill-auto"]), /undefined|null|feature\/x/);
  assert.doesNotMatch(html, /8765|8766|daily_runs = 50|12 \/ 50|需要人处理时响铃/);
  // 本机信息按样子查，不写出具体的名字：盘符路径、用户目录、GitHub 地址、「分支 @ 提交号」
  assert.doesNotMatch(html, /\b[A-Za-z]:(?:\\|\/(?!\/))|\/(?:Users|home)\/|github\.com|@ ?[0-9a-f]{7,40}\b/);
  // 没有数据时，设置页里带斜杠的只有配置文件的相对路径，没有写死的「用户名/仓库」
  assert.deepEqual((text(sections).match(/[\w.-]+\/[\w.-]+/g) || []).filter((s) => !s.startsWith(".nexus/")), []);
});

test("提醒按接口解释已加载、未配置和错误，模型按成员 key 匹配，接口内容一律是文本", async () => {
  const { loadChat, refreshPage, calls, reply, text, cards, sections } = settings();
  reply({ group: "demo", groups: [], members: [
    { key: "agy", name: "其他", command: [] }, { key: "codex", name: "别名", command: ["cli", "-m", markup] },
  ] });
  await loadChat("");
  assert.match(calls[0][1], /^\/api\/chat\/state\?after=/);
  async function refreshNotify(data, status) {
    reply({ ...state, project: markup, project_name: markup, agents: [{ name: "codex" }, { name: "agy" }] });
    reply({ ...auto, halt: markup });
    reply({ branch: markup });
    reply(data, status);
    reply({ grants: {}, keys: [] });
    reply({ connections: [] });
    await refreshPage();
    assert.deepEqual(calls.slice(-4), [["GET", "/api/auto/notify", undefined], ["GET", "/api/auth/keys", undefined], ["GET", "/api/connections", undefined],
      ["GET", "/api/hub/doctor", undefined]]);  // 只在设置页读这四个
    return text(cards[4]);
  }
  const loaded = await refreshNotify({ owner: true, loaded: true, repo: markup, checked: "2026-02-12T00:00:00Z" });
  for (const card of [cards[2], cards[3], cards[4], cards[6], cards[10]]) assert.ok(text(card).includes(markup));
  assert.match(text(cards[3]), /Google · Antigravity \(agy\)默认模型/);
  assert.match(loaded, /gh 状态见 \.nexus\/notify\.toml.*最近检查.*当前打开的提醒见 \.nexus\/notify\.toml/);
  assert.doesNotMatch(loaded, /已登录|0 条/);
  assert.match(await refreshNotify({ loaded: false }), /打开开关时读取 HEAD/);
  assert.match(await refreshNotify({ loaded: true, repo: null }), /未配置/);
  assert.ok((await refreshNotify({ problem: markup })).includes("GitHub 提醒没发出去（不影响自动流转）：" + markup));
  assert.match(await refreshNotify({ error: "暂时不可用" }, 503), /暂时不可用/);
  assert.equal(find(sections, "IMG").length + find(sections, "SCRIPT").length, 0);
  assert.doesNotMatch(html, /\.innerHTML\s*=|insertAdjacentHTML/);
});
