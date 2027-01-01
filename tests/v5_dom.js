// V5 测试共用页面脚本、虚拟 DOM 和请求队列。
"use strict";
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const read = (file) => fs.readFileSync(path.join(__dirname, file), "utf8");
const fakeDOM = read("test_chat_page.py").match(/FAKE_DOM = r"""([\s\S]*?)"""/)[1];
const v5 = read("../nexus/static/v5.html"), html = v5;
const script = html.slice(html.indexOf("<script>") + "<script>".length, html.lastIndexOf("\nrender();"));
const startup = html.slice(html.lastIndexOf("\nrender();"), html.lastIndexOf("</script>"));  // 打开页面时最后执行的几行，默认不跑，见 boot()

// 「复制指令」应当复制的全文（SPEC 第 8 节）；service 是 Antigravity 里的服务名
const instruction = (key, service) => `调用 nexus 的 claim_task("${key}")（nexus 工具可能是延迟加载的，如果在工具列表里看不到，先列出所有 MCP 服务器和工具再找；`
  + `在 Antigravity 中服务名是 ${service}），先确认返回的项目名与当前工作区一致，然后按 AGENTS.md 执行。`;

function page(hash = "", localStorage, initialRender = true, matchMedia, pathname = "/v5", browser = {}) {  // pathname：/p/<名称>/ 模拟子项目页面（H2）；browser：window 上另外的东西和 locks（T-090），浏览器的语言 language，full 是连页面里写好的文字也读进来（T-150）；source 是另一个页面的 html，这时只建好页面、不跑脚本（T-151，见 chatFull）
  const calls = [], replies = [], copied = [], sources = [], streams = [];
  const shots = { calls: [], reply: { data: { before: null, shots: [], note: "这次没有改页面" }, status: 200 } };  // 审查页的截图列表（T-089），测试可以换掉 reply
  let routes = null, timers = [], timerId = 0, limits = [];  // limits：请求的超时，由 expire() 触发
  const orAbort = (answer, signal) => !signal ? answer : signal.aborted ? Promise.reject(signal.reason)  // 已经中止的不会再有 abort 事件，和浏览器一样立即拒绝
    : Promise.race([answer, new Promise((_, reject) => signal.addEventListener("abort", () => reject(signal.reason)))]);
  const location = { hash, pathname, href: pathname + hash, origin: "http://localhost:8765",
    replace(fragment) { this.hash = fragment; this.href = pathname + fragment; } };  // 浏览器随后才触发 hashchange，测试里自己调用 navigate()
  const { locks, language, full, source, ...extra } = browser, html = source || v5;
  const window = { isSecureContext: true, matchMedia, addEventListener(k, fn) { this["on" + k] = fn; }, ...extra };
  function navigate(fragment) {
    assert.ok(fragment.startsWith("#"));
    location.hash = fragment === "#" ? "" : fragment;
    location.href = pathname + location.hash;
    window.onhashchange();
  }
  const context = vm.createContext({
    location, window, navigate, localStorage, navigator: { locks, language, clipboard: { writeText: (s) => copied.push(s) } },
    setTimeout(fn, ms) { timers.push({ id: ++timerId, fn, ms }); return timerId; },  // 只记下来，由 elapse() 触发
    clearTimeout(id) { timers = timers.filter((t) => t.id !== id); },
    setInterval() {},
    AbortSignal: { timeout(ms) { const c = new AbortController(); limits.push({ ms, abort: () => c.abort() }); return c.signal; } },
    EventSource: class {
      static CLOSED = 2;
      readyState = 0;
      constructor(url) { sources.push(url); streams.push(this); }
      close() { this.readyState = 2; }
    },
    async fetch(url, opts) {
      const method = opts.method || "GET";
      if (!routes && /\/shots$/.test(url)) {  // 截图列表和其他请求同时发出：单独应答、单独记录，不占用 reply() 的先后顺序
        shots.calls.push(url);
        const { data, status } = await shots.reply;
        return { ok: status === 200, status, json: async () => data };
      }
      calls.push([method, url, opts.body && JSON.parse(opts.body)]);
      if (method === "POST") assert.equal(opts.headers["Content-Type"], "application/json");
      const { data, status } = await orAbort(routes ? routes(url) : replies.shift(), opts.signal);
      return { ok: status === 200, status, json: async () => orAbort(data, opts.signal) };  // data 可以是 Promise：回应的正文还没收完
    },
  });
  const { boxes, text, changes, focused } = vm.runInContext(fakeDOM + String.raw`
    const Node = FakeEl, boxes = {}, BOOLEAN = ["disabled", "hidden", "checked", "open"], FOCUSABLE = ["A", "BUTTON", "SELECT", "INPUT", "TEXTAREA", "SUMMARY"];
    const layers = [];  // 打开着的弹窗，后打开的在上面；只有最上面的点得到
    document.hidden = false;
    document.addEventListener = (k, fn) => { document["on" + k] = fn; };
    const touched = [];  // 页面上的节点每改一次记一条（增删节点、改文字、改属性），见 changes()
    const touch = (node, what) => { if (node.isConnected) touched.push([what, node]); };
    const after = (node) => { const all = node.parentNode?.childNodes || []; return all[all.indexOf(node) + 1] || null; };
    function detach(node) {  // 和浏览器一样：节点离开页面，里面的焦点就丢了
      const from = node.parentNode;
      if (!from) return;
      touch(node, "remove");
      if (node.contains?.(document.activeElement)) document.activeElement = document.body;
      from.childNodes.splice(from.childNodes.indexOf(node), 1);
      node.parentNode = null;
    }
    class FakeText {
      nodeType = 3;
      constructor(s) { this.value = s; }
      get data() { return this.value; }
      set data(s) { this.value = s; touch(this, "text"); }
      get isConnected() { return !!this.parentNode?.isConnected; }
      get nextSibling() { return after(this); }
      contains(node) { return node === this; }
      remove() { detach(this); }
    }
    // 文字在 childNodes 里是文本节点，在 children 里仍是字符串（各测试按字符串读）
    class Control extends FakeEl {
      hidden = false;
      get nodeType() { return 1; }
      get children() { return this.childNodes.map((n) => n instanceof FakeText ? n.data : n); }
      set children(k) { this.childNodes = []; this.append(...k); }
      append(...k) { for (const n of k) this.insertBefore(n, null); }
      replaceChildren(...k) { for (const n of [...this.childNodes]) detach(n); this.append(...k); }
      insertBefore(n, ref) {
        const node = n !== null && typeof n === "object" ? n : new FakeText(String(n));
        detach(node);
        const i = ref ? this.childNodes.indexOf(ref) : this.childNodes.length;
        if (i < 0) throw Error("insertBefore 的参照节点不在这里");
        this.childNodes.splice(i, 0, node);
        node.parentNode = this;
        touch(node, "add");
      }
      remove() { detach(this); }
      get firstChild() { return this.childNodes[0] || null; }
      get nextSibling() { return after(this); }
      get up() { return this.parentNode || this.outer; }  // outer：html 里包着它的那个带 id 的元素
      get isConnected() { return this.up ? !!this.up.isConnected : !!this.inPage; }
      contains(node) { for (let n = node; n; n = n.up || n.parentNode) if (n === this) return true; return false; }
      matches(selector) {
        return selector === "*" || selector.split(",").some((one) => {
          const [, tag, id, attr] = /^(?:([a-z]+)|#([\w-]+)|\[([\w-]+)\])$/.exec(one.trim()) || [];
          if (!tag && !id && !attr) throw Error("不认识的选择器：" + one);
          return tag ? this.tagName === tag.toUpperCase() : id ? this.id === id : this.attributes.some((a) => a.name === attr);
        });
      }
      closest(selector) { for (let n = this; n; n = n.up) if (n.matches(selector)) return n; return null; }
      querySelectorAll(selector) {
        const inner = Object.values(boxes).filter((b) => !b.parentNode && b.outer === this);
        return [...this.childNodes, ...inner].filter((n) => n instanceof Control)
          .flatMap((n) => [...(n.matches(selector) ? [n] : []), ...n.querySelectorAll(selector)]);
      }
      get attributes() {
        const skip = ["tagName", "childNodes", "parentNode", "outer", "inPage", "dataset", "captured", "className", "style",
          ...(["SELECT", "INPUT", "TEXTAREA"].includes(this.tagName) ? ["value"] : [])];
        const own = Object.entries(this).filter(([k, v]) => !skip.includes(k) && !k.startsWith("on") && typeof v !== "function"
          && v != null && v !== false && !(k === "title" && v === ""));
        const css = this.getAttribute("style");
        return [...own, ...(this.className ? [["class", this.className]] : []), ...(css ? [["style", css]] : [])].map(([name, value]) => ({ name, value }));
      }
      set textContent(s) { this.replaceChildren(String(s)); }
      get textContent() { return text(this); }
      set innerHTML(s) { throw Error("不能使用 innerHTML"); }
      setAttribute(k, v) {
        if (k === "class" && !this.isSVG) this.className = v;
        else if (k === "style" && v.startsWith("{")) Object.assign(this.style, JSON.parse(v));  // 逐项写 style 得到的，见 getAttribute
        else this[k] = v;
        touch(this, k);
      }
      getAttribute(k) {
        if (k === "class" && !this.isSVG) return this.className;
        if (k !== "style" || typeof this.style === "string") return this[k];
        const css = JSON.stringify(this.style);
        return css === "{}" ? undefined : css;
      }
      removeAttribute(k) {
        if (k === "class" && !this.isSVG) this.className = "";
        else if (k === "style") this.style = { setProperty(k, v) { this[k] = v; } };
        else if (BOOLEAN.includes(k)) this[k] = false;
        else if (k === "title") this.title = "";
        else delete this[k];
        touch(this, k);
      }
      addEventListener(k, fn) { this["on" + k] = fn; }
      focus() {
        if (this.disabled || !this.isConnected || this.closest("[hidden]") || (!FOCUSABLE.includes(this.tagName) && this.tabindex == null)) return;
        const old = document.activeElement;
        if (old === this) return;
        document.activeElement = this;
        old.onblur?.({});
      }
      blur() {
        if (document.activeElement !== this) return;
        document.activeElement = document.body;
        this.onblur?.({});
      }
      setPointerCapture(id) { this.captured = id; }
      close() {  // 浏览器强制关闭也是这样：不经过 cancel，只有 close 事件
        if (!this.open) return;
        this.open = false;
        layers.splice(layers.indexOf(this), 1);
        this.onclose?.({});
      }
      showModal() {
        if (this.open) return;
        this.open = true;
        layers.push(this);
      }
      click() {
        if (this.disabled) return;
        if (this.onclick) return this.onclick({ currentTarget: this, preventDefault() {} });
        if (this.tagName === "A") return navigate(this.href);
        throw Error("没有绑定点击事件");
      }
      check() { this.checked = true; this.onchange(); }
      escape() {
        let prevented = false;
        if (this.oncancel) this.oncancel({ preventDefault() { prevented = true; } });
        if (!prevented) this.close();
      }
    }
    document.createElement = (tag) => new Control(tag);
    document.createElementNS = (ns, tag) => {  // 接力线的 SVG（T-077）
      if (ns !== "http://www.w3.org/2000/svg") throw Error("SVG 命名空间不对：" + ns);
      return Object.defineProperty(new Control(tag), "isSVG", { value: true });
    };
    document.documentElement = document.createElement("html");
    document.activeElement = document.body = new Control("body");
    const within = (node, id) => node.id === id ? node : (node.childNodes || []).reduce((found, n) => found || within(n, id), null);
    document.getElementById = (id) => boxes[id] || Object.values(boxes).reduce((found, box) => found || within(box, id), null);
    function changes(...regions) {  // 上次调用以后，这些区域里改过什么
      return touched.splice(0).filter(([, node]) => regions.some((id) => boxes[id].contains(node))).map(([what, node]) => what + " " + (node.tagName || node.data));
    }
    ({ boxes, text, changes, focused: () => document.activeElement })
  `, context);
  for (const [markup, tag, id] of html.matchAll(/<(\w+)\b[^>]*\bid="([^"]+)"[^>]*>/g)) {
    boxes[id] = vm.runInContext("document.createElement(" + JSON.stringify(tag) + ")", context);
    const box = boxes[id];
    box.id = id;
    box.href = markup.match(/href="([^"]+)"/)?.[1];
    box.checked = /\bchecked\b/.test(markup);
    box.hidden = /\bhidden\b/.test(markup);
    box.tabindex = markup.match(/tabindex="([^"]+)"/)?.[1];
    box.inPage = true;
  }
  const open = [];  // 记下每个带 id 的元素在 html 里被谁包着，closest / querySelectorAll 用
  for (const [, end, tag, rest] of html.slice(html.indexOf("<body>") + 6, html.indexOf("<script>")).matchAll(/<(\/?)(\w+)([^>]*)>/g)) {
    if (end) { open.length = open.findLastIndex((n) => n.tag === tag); continue; }
    const id = rest.match(/\bid="([^"]+)"/)?.[1];
    if (id) boxes[id].outer = boxes[open.findLast((n) => n.id)?.id];
    if (!rest.endsWith("/") && !["input", "br", "hr", "img"].includes(tag)) open.push({ tag, id });
  }
  if (full) {  // 按 html 建出整棵树：没有 id 的元素、写好的文字和属性都在，带 id 的仍是 boxes 里的那一个
    const body = vm.runInContext("document.body", context), stack = [body];
    body.inPage = true;
    for (const [, tag, rest, words] of html.slice(html.indexOf("<body>") + 6, html.indexOf("<script>")).replace(/<!--[\s\S]*?-->/g, "").matchAll(/<(\/?\w+)([^>]*)>|([^<]+)/g)) {
      if (words !== undefined) { if (words.trim()) stack.at(-1).append(words); continue; }
      if (tag.startsWith("/")) { stack.length = stack.findLastIndex((n) => n.tagName === tag.slice(1).toUpperCase()); continue; }
      const node = boxes[rest.match(/\bid="([^"]+)"/)?.[1]] || vm.runInContext("document.createElement(" + JSON.stringify(tag) + ")", context);
      for (const [, name, value] of rest.matchAll(/([\w-]+)(?:="([^"]*)")?/g)) if (!["id", "style", "type"].includes(name)) node.setAttribute(name, value ?? true);
      stack.at(-1).append(node);
      if (!rest.endsWith("/") && !["input", "br", "hr", "img"].includes(tag)) stack.push(node);
    }
  }
  if (source) return { context, window, location, boxes, calls, replies, text, root: vm.runInContext("document.documentElement", context) };
  boxes.workbench.append(boxes.chat);
  vm.runInContext(script, context);
  const ui = vm.runInContext(`
    const refreshPage = refresh;
    let refreshes = 0;
    refresh = async () => { refreshes++; };
    ({
      refreshPage, loadChat, root: document.documentElement, refreshes: () => refreshes,
      renderState(s, a, p) { S = s; A = a; P = p; render(); },
    })
  `, context);
  const task = { key: "T-007", id: 7, title: "测试" };
  const push = { branch: "dev", remote: "origin", upstream: "dev", ahead: 2, behind: 0 };
  function show(status = "approve", auto = null, git = push, project_name = "cgm") {
    const current = status ? { ...task, status } : null;
    const done = { key: "T-006", id: 6, title: "完成", status: "done" };
    ui.renderState({ project_name, in_flight: current, tasks: current ? [current, done] : [done] }, auto, git);
  }
  const buttons = (node = boxes["task-actions"]) => node.tagName === "BUTTON" ? [node]
    : typeof node === "string" ? [] : Array.from(node.children).flatMap(buttons);
  const click = (label) => buttons().find((b) => text(b) === label).click();
  const reply = (data = {}, status = 200) => replies.push({ data, status });
  if (initialRender) show();
  const run = (code) => vm.runInContext(code, context);  // 直接调用页面脚本里的函数
  const flush = async () => { for (let i = 0; i < 5; i++) await new Promise((resolve) => setImmediate(resolve)); };
  // 按真实顺序打开页面：恢复真正的 refresh()，再执行页面最后的启动代码。serve(url) 返回 { data, status }，也可以返回 Promise（请求还没完成）
  async function boot(serve) {
    routes = serve;
    run("refresh = refreshPage");
    run(startup);
    await flush();
  }
  async function message(data) {  // 事件流收到一条消息：hello 或 changed
    const es = streams.at(-1);
    es.readyState = 1;
    es.onmessage({ data });
    await flush();
  }
  async function streamError(closed = false) {  // 事件流断开：closed 是服务端拒绝，否则浏览器会自己重连
    const es = streams.at(-1);
    es.readyState = closed ? 2 : 0;
    es.onerror();
    await flush();
  }
  async function elapse(ms) {  // 触发已经登记的、不超过 ms 的定时器
    const due = timers.filter((t) => t.ms <= ms);
    timers = timers.filter((t) => t.ms > ms);
    for (const t of due) t.fn();
    await flush();
  }
  async function expire(ms) {  // 不超过 ms 的请求超时都到点
    const due = limits.filter((l) => l.ms <= ms);
    limits = limits.filter((l) => l.ms > ms);
    for (const l of due) l.abort();
    await flush();
  }
  function hold() {  // 下一个请求先不回应；调用返回的函数才回应
    let answer;
    replies.push(new Promise((resolve) => { answer = async (data = {}, status = 200) => { resolve({ data, status }); await flush(); }; }));
    return answer;
  }
  async function setVisible(on) {  // 切走、切回这个标签页
    run(`document.hidden = ${!on}; document.onvisibilitychange();`);
    await flush();
  }
  const live = () => streams.filter((s) => s.readyState !== 2).length;  // 还占着的长连接
  const topDialog = () => run("layers.at(-1)?.id");
  return { ...ui, boot, message, streamError, elapse, expire, hold, setVisible, live, topDialog, flush, boxes, calls, shots, copied, sources, location, navigate, run, task, push, show, buttons, click, reply, text, changes: (...regions) => Array.from(changes(...regions)), focused };
}

const chat = read("../nexus/static/chat.html");
const chatTr = "let EN = null;\n" + chat.slice(chat.indexOf("function trKey("), chat.indexOf("function savedLang("));  // 单独取出群聊页的函数来跑时要带上的：中文界面的 tr（T-151）
const origin = "http://localhost:8765";

function storage(initial) {
  const data = new Map([["nexus:theme", initial]]);
  return { getItem: (key) => data.get(key) ?? null, setItem: (key, value) => data.set(key, value) };
}

function system(light, wide = false) {  // 页面只用两个媒体查询：系统浅色、宽屏（不窄于 1920px）
  const media = (matches) => {
    const listeners = [];
    return {
      matches,
      addEventListener(type, fn) { assert.equal(type, "change"); listeners.push(fn); },
      set(value) { this.matches = value; for (const fn of listeners) fn(this); },
    };
  };
  const queries = { "(prefers-color-scheme: light)": media(light), "(min-width: 1920px)": media(wide) };
  return {
    matchMedia(query) { assert.ok(queries[query], query); return queries[query]; },
    set(value) { queries["(prefers-color-scheme: light)"].set(value); },
    setWide(value) { queries["(min-width: 1920px)"].set(value); },
  };
}

function chatPage(search, localStorage, os, embedded = false) {
  const root = { dataset: {}, style: { setProperty(k, v) { this[k] = v; } } };
  const window = { matchMedia: os?.matchMedia, addEventListener(type, fn) { this["on" + type] = fn; } };
  window.parent = embedded ? {} : window;
  const script = chat.match(/<script>([\s\S]*?\ninitTheme\(\);)/)[1];
  const document = { documentElement: root, body: { classList: { toggle() {} } } };
  vm.runInNewContext(script, { window, document, location: { search, origin }, URLSearchParams, localStorage });
  return { window, root };
}

// 完整地打开群聊页：和上面的 page() 用同一套虚拟 DOM，跑完整个脚本（T-151）。serve(url, method) 返回接口的数据，有 error 就是失败；
// 排版量不出来，每条消息都当成有 rows 行
function chatFull(serve, { search = "", localStorage, language, embedded = false, rows = 1 } = {}) {
  const parent = { postMessage() {} };
  const p = page("", localStorage, false, undefined, "/chat", { full: true, source: chat, language });
  Object.assign(p.location, { search, port: "8765" });
  for (const box of Object.values(p.boxes)) if (["INPUT", "TEXTAREA"].includes(box.tagName)) box.value ??= "";
  p.window.parent = embedded ? parent : p.window;
  const listeners = {};
  p.window.addEventListener = (k, fn) => (listeners[k] ||= []).push(fn);
  Object.assign(p.context, { URL, URLSearchParams, getSelection: () => "", ResizeObserver: class { observe() {} },
    async fetch(url, opts) {
      p.calls.push([opts.method || "GET", url, opts.body && JSON.parse(opts.body)]);
      const data = await serve(url, opts.method || "GET");
      return { ok: !data?.error, status: data?.error ? 400 : 200, json: async () => data };
    } });
  const run = (code) => vm.runInContext(code, p.context);
  run(`{  // 群聊页用到的几个选择器
    const inside = (test) => document.body.querySelectorAll("*").filter(test);
    const known = { "body *": () => inside(() => true), "#mode button": () => boxes.mode.querySelectorAll("button"), "#log > .msg": () => inside((n) => n.dataset.text != null),
      ".proposal > button": () => inside((n) => n.tagName === "BUTTON" && n.parentNode.className === "proposal") };
    document.querySelector = (one) => inside((n) => "." + n.className === one)[0];
    document.querySelectorAll = (many) => known[many]();
  }`);
  run(chat.slice(chat.indexOf("<script>") + 8, chat.lastIndexOf("</script>")));
  run(`textRows = () => Array.from({ length: ${rows} }, (_, i) => i * 20 + 20)`);
  const flush = async () => { for (let i = 0; i < 8; i++) await new Promise((resolve) => setImmediate(resolve)); };
  return { ...p, run, flush, listeners, parent };
}

const styles = (source) => source.match(/<style>([\s\S]*?)<\/style>/)[1];
// 取出某条 @media 规则的整块内容（按花括号配对）
function mediaBlocks(css, query) {
  const blocks = [];
  for (let at = css.indexOf(query); at >= 0; at = css.indexOf(query, at + 1)) {
    let depth = 0, i = css.indexOf("{", at);
    const start = i;
    for (; i < css.length; i++) {
      if (css[i] === "{") depth++;
      if (css[i] === "}" && --depth === 0) break;
    }
    blocks.push(css.slice(start + 1, i));
  }
  return blocks;
}
const themes = /:root(?:\[data-theme="(\w+)"\])?\s*\{([^}]+)\}/g;
function palettes(source) {
  return Object.fromEntries(Array.from(styles(source).matchAll(themes), ([, mode, body]) => [mode || "dark",
    Object.fromEntries(Array.from(body.matchAll(/--([\w-]+):\s*([^;]+);/g), ([, k, v]) => [k, v]))]));
}

function luminance(hex) {
  assert.match(hex, /^#[0-9a-f]{6}$/i);
  const [r, g, b] = hex.slice(1).match(/../g).map(pair => parseInt(pair, 16) / 255)
    .map(x => x <= .04045 ? x / 12.92 : ((x + .055) / 1.055) ** 2.4);
  return .2126 * r + .7152 * g + .0722 * b;
}

module.exports = { html, page, instruction, chat, chatTr, origin, storage, system, chatPage, chatFull, styles, mediaBlocks, themes, palettes, luminance };
