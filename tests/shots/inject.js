// 截图时插在页面 <head> 最前面（tests/test_shots.py 替换 __CFG__）：固定当前时间、把事件流换成替身、收集脚本报错，最后把检查用的事实交回测试。
// 只收集事实，合不合格由测试判断。看板和它里面的群聊 iframe 都会插入；报错记在最外层页面，由它统一上报。
(() => {
  "use strict";
  const cfg = __CFG__, RealDate = Date;
  window.Date = new Proxy(RealDate, {
    construct: (target, args, self) => Reflect.construct(target, args.length ? args : [cfg.now], self),
    apply: () => new RealDate(cfg.now).toString(),
    get: (target, key) => key === "now" ? () => cfg.now : Reflect.get(target, key),
  });
  window.EventSource = class {  // 只发一次 hello，之后不再推送；不建立连接
    static CONNECTING = 0; static OPEN = 1; static CLOSED = 2;
    constructor(url) {
      this.url = url;
      this.readyState = 1;
      setTimeout(() => this.onmessage?.({ data: "hello" }), 0);
    }
    close() { this.readyState = 2; }
  };
  for (const [key, value] of Object.entries(cfg.storage)) localStorage.setItem(key, value);

  const top = window.top, errors = top.__shotErrors ??= [];
  const note = (text) => errors.push(`${location.pathname}：${text}`);
  window.addEventListener("error", (e) => note(e.message ? `${e.message}（第 ${e.lineno} 行）` : `加载失败 ${e.target?.src || e.target?.href || e.target?.tagName}`), true);
  window.addEventListener("unhandledrejection", (e) => note(`未处理的 Promise 错误：${e.reason?.message || e.reason}`));
  const consoleError = console.error;
  console.error = (...args) => { note(`console.error：${args.join(" ")}`); consoleError.apply(console, args); };

  const realFetch = window.fetch;
  window.fetch = (url, options) => realFetch(url, options).then((res) => {  // 页面会接住读取失败、只显示一行字，这里也要记下来
    if (!res.ok) note(`请求失败 ${url}（HTTP ${res.status}）`);
    return res;
  }, (e) => { note(`请求失败 ${url}（${e.message}）`); throw e; });

  document.addEventListener("DOMContentLoaded", () => {  // 动画和过渡停在最终状态，输入光标不闪
    const style = document.createElement("style");
    style.textContent = "*, *::before, *::after { animation: none !important; transition: none !important; caret-color: transparent !important; }";
    document.head.append(style);
  });
  if (window !== top) return;

  // 代码、表格和 Diff 里的长行本来就在自己的框里横向滚动，不算
  const OWN_SCROLL = "pre, .tablewrap, #diff-lines";
  const nameOf = (e) => e.id ? `#${e.id}` : e.tagName.toLowerCase() + (typeof e.className === "string" && e.className ? "." + e.className.trim().split(/\s+/).join(".") : "");
  function overflows(doc, where) {
    const root = doc.documentElement, out = [];
    if (root.scrollWidth > root.clientWidth) out.push(`${where}整页（内容宽 ${root.scrollWidth}，可见 ${root.clientWidth}）`);
    for (const e of doc.body.querySelectorAll("*"))
      if (e.scrollWidth > e.clientWidth && e.clientWidth && !e.closest(OWN_SCROLL) && /auto|scroll/.test(doc.defaultView.getComputedStyle(e).overflowX))
        out.push(`${where}${nameOf(e)}（内容宽 ${e.scrollWidth}，可见 ${e.clientWidth}）`);
    return out;
  }
  function shown(e) {  // 按钮真正露出来的那一块：在滚动框里滚出去的部分不算
    let { left, top, right, bottom } = e.getBoundingClientRect();
    for (let p = e.parentElement; p; p = p.parentElement) {
      if (getComputedStyle(p).overflow === "visible") continue;
      const box = p.getBoundingClientRect();
      left = Math.max(left, box.left); top = Math.max(top, box.top); right = Math.min(right, box.right); bottom = Math.min(bottom, box.bottom);
    }
    return { left, top, right, bottom };
  }
  const cross = (a, b) => Math.min(a.right, b.right) - Math.max(a.left, b.left) > 1 && Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top) > 1;
  function overlaps(where) {  // 同一块地方里互相压住的按钮
    const all = Array.from(document.querySelectorAll(where)).filter((e) => e.getClientRects().length).map((e) => [e.innerText, shown(e)])
      .filter(([, box]) => cross(box, box));
    return all.flatMap(([name, box], i) => all.slice(i + 1).filter(([, other]) => cross(box, other)).map(([other]) => `「${name}」和「${other}」`));
  }
  function clipped(where) {  // 自己的文字放不下，或者左右被外面的框裁掉的（英文比中文长，T-150）
    return Array.from(document.querySelectorAll(where)).filter((e) => e.getClientRects().length).filter((e) => {
      const box = e.getBoundingClientRect(), part = shown(e);
      return e.scrollWidth > e.clientWidth + 1 && e.clientWidth || part.left > box.left + 1 || part.right < box.right - 1 || box.right > innerWidth + 1;
    }).map((e) => `「${e.innerText}」`);
  }
  function hints(doc) {  // 输入框里写不下的提示文字：借它自己的值量一下，马上还原。多行的框会换行，看高度；单行的看宽度
    return Array.from(doc.querySelectorAll("input[placeholder], textarea[placeholder]")).filter((e) => e.getClientRects().length && !e.value).filter((e) => {
      e.value = e.placeholder;
      const cut = e.scrollWidth > e.clientWidth + 1 || e.tagName === "TEXTAREA" && e.scrollHeight > e.clientHeight + 1;
      e.value = "";
      return cut;
    }).map((e) => `输入框提示「${e.placeholder}」`);
  }
  function seen(root) {  // 图片里真正看得到的文字：滚出去的、被裁掉一部分的都不算
    const out = [], walk = document.createTreeWalker(root, NodeFilter.SHOW_TEXT), range = document.createRange();
    while (walk.nextNode()) {
      range.selectNodeContents(walk.currentNode);
      const box = range.getBoundingClientRect(), clip = shown(walk.currentNode.parentElement);
      if (box.width && box.top >= Math.max(clip.top, 0) - 1 && box.bottom <= Math.min(clip.bottom, innerHeight) + 1
        && box.left >= Math.max(clip.left, 0) - 1 && box.right <= Math.min(clip.right, innerWidth) + 1) out.push(walk.currentNode.data);
    }
    return out;
  }
  function report() {
    for (const e of cfg.bottom ? document.querySelectorAll(cfg.bottom) : []) e.scrollTop = e.scrollHeight;
    if (cfg.view) button(cfg.view)?.scrollIntoView({ block: "nearest" });
    const frames = Array.from(document.querySelectorAll("iframe")).filter((f) => f.getClientRects().length && f.contentDocument?.body);
    const mains = Array.from(document.querySelectorAll("main")).filter((m) => m.getClientRects().length);
    const side = Array.from(document.querySelectorAll("section.right")).filter((e) => e.getClientRects().length);
    const dialogs = Array.from(document.querySelectorAll("dialog[open]"));
    const text = [...[...mains, ...side, ...dialogs].map((m) => m.innerText),...frames.map((f) => f.contentDocument.body.innerText)].join("\n");
    const bar = "header.top :is(.tab, .btn, .ib, .qbar, .pill, #auto-state, #pill-auto, .auto-switch)";
    // 左栏的页签、向导的四步、弹窗里的按钮，以及独立群聊页的标签和按钮（T-151）
    const more = ":is(#git-nav, #security-nav, #settings-nav) .sess, #guide-steps li, dialog[open] .btn, .topbar .pill, main.shell button, main.shell .badge";
    const facts = { width: innerWidth, height: innerHeight, theme: document.documentElement.dataset.theme || "", lang: document.documentElement.lang, mains: mains.map(nameOf), text, errors,
      crowded: [...overlaps(bar), ...clipped("header.top :is(.tab, .btn, .qbar, #pill-conn, #auto-state), main .btn, main label, aside.left .btn, section.right .btn"), ...overlaps(".topbar .pill, .chat-actions > *"), ...clipped(more), ...hints(document), ...frames.flatMap((f) => hints(f.contentDocument))],  // 顶栏挤在一起的、文字被截断的（T-150）
      overlap: [...overlaps("main .btn, section.right .btn"), ...overlaps("dialog[open] .btn")],  // 弹窗本来就盖在页面上，和页面的按钮不算重叠
      seen: (dialogs.length ? dialogs : [...mains, ...side]).flatMap(seen).join("\n"),  // 开着弹窗时，下面的页面被盖住了
      checked: document.querySelectorAll('dialog[open] input[type="radio"]:checked').length,
      overflow: [...overflows(document, ""), ...frames.flatMap((f) => overflows(f.contentDocument, "群聊里的 "))] };
    const post = new XMLHttpRequest();  // 同步：截图前后随时可能退出，不留没发完的请求
    post.open("POST", "/__shots/report", false);
    post.send(JSON.stringify(facts));
  }
  // 浏览器窗口的边框占掉一些位置，截图那一刻才把页面调成图片的大小；所以调整之后再上报一次，测试以最后一次为准，检查的就是图片里的排版。
  // requestAnimationFrame 排在页面自己的 resize 和屏宽变化处理之后。
  function button(name) {  // 按文字找按钮，和人一样：开着弹窗时只点得到弹窗里的
    const root = document.querySelector("dialog[open]") || document.body;
    return Array.from(root.querySelectorAll("button")).find((b) => b.innerText === name && !b.disabled && b.getClientRects().length);
  }
  function press(name) {
    const found = button(name);
    found ? found.click() : note(`点不到按钮「${name}」`);
  }
  window.addEventListener("load", () => cfg.press.forEach((name, i) => setTimeout(() => press(name), 1000 + i * 600)));
  window.addEventListener("load", () => setTimeout(() => {
    report();
    window.addEventListener("resize", () => requestAnimationFrame(report));
  }, cfg.settle));
})();
