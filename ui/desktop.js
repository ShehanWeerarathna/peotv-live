// Desktop layer for the Windows build (Edge WebView2 via pywebview).
// peolive_win.py injects this into app.html. It does what the Qt build does in
// Python: maps keys to App.key(), passes messages to Python, and shows the menu.
// It also adds mouse support: a visible cursor that hides while you watch,
// header and player buttons, right-click menu, double-click for full screen.
(function () {
  "use strict";

  // ---------- bridge to Python (pywebview injects its API after the page loads)
  const queue = [];
  const api = () => window.pywebview && window.pywebview.api;
  function call(name, ...args) {
    const a = api();
    if (a && a[name]) return a[name](...args);
    return new Promise((resolve) => queue.push([name, args, resolve]));
  }
  window.addEventListener("pywebviewready", () => {
    while (queue.length) {
      const [name, args, resolve] = queue.shift();
      resolve(api()[name](...args));
    }
  });
  window.__peoliveBridge = (type, data) => { call("ui_message", type, data); };

  // ---------- styles
  const css = `
    html, body { cursor: default; }
    body.mouse-idle, body.mouse-idle * { cursor: none !important; }
    .card { cursor: pointer; }
    .card:hover:not(.focus) { outline-color: rgba(255,255,255,.35); }
    header { align-items: center; }
    .dbtns { display: flex; gap: calc(1 * var(--s)); margin-left: calc(2 * var(--s)); }
    .dbtn { appearance: none; border: 0; margin: 0; cursor: pointer; color: var(--text);
      background: rgba(255,255,255,.08); font: inherit; font-size: max(13px, calc(1.9 * var(--s)));
      padding: calc(.8 * var(--s)) calc(1.8 * var(--s)); border-radius: 999px; white-space: nowrap; }
    .dbtn:hover { background: rgba(255,255,255,.2); }
    @media (max-width: 1000px) { header .hint { display: none; } .dbtns { margin-left: auto; } }
    #dctl { position: absolute; left: 0; right: 0; top: 0; z-index: 5; display: flex;
      justify-content: space-between; padding: calc(2.5 * var(--s)) calc(3 * var(--s));
      background: linear-gradient(180deg, rgba(0,0,0,.75), rgba(0,0,0,0));
      opacity: 0; pointer-events: none; transition: opacity .25s ease; }
    #dctl > div { display: flex; gap: calc(1 * var(--s)); }
    body.mouse-active #dctl { opacity: 1; pointer-events: auto; }
    #dmenu { position: fixed; inset: 0; z-index: 2147483000; display: none; }
    #dmenu.open { display: block; }
    #dmenu .box { position: absolute; min-width: 260px; padding: 6px;
      background: #161d36; border: 1px solid rgba(255,255,255,.12); border-radius: 12px;
      box-shadow: 0 16px 48px rgba(0,0,0,.6); }
    #dmenu .item { display: flex; align-items: center; gap: 12px; padding: 11px 18px;
      border-radius: 8px; font-size: max(15px, calc(2.1 * var(--s))); white-space: nowrap; cursor: pointer; }
    #dmenu .item .ck { width: 1.1em; color: var(--accent); }
    #dmenu .item .k { margin-left: auto; padding-left: 24px; color: var(--muted); font-size: .85em; }
    #dmenu .item.sel { background: #2d7be5; color: #fff; }
    #dmenu .item.sel .ck, #dmenu .item.sel .k { color: #fff; }
    #dmenu .sep { height: 1px; margin: 6px 4px; background: rgba(255,255,255,.12); }
  `;
  const style = document.createElement("style");
  style.textContent = css;
  document.head.appendChild(style);

  const playing = () => document.body.classList.contains("playing");

  // ---------- menu (keyboard + mouse)
  const Menu = {
    el: null, box: null, items: [], rows: [], idx: 0, open: false, token: 0,
    async show(x, y) {
      const t = ++this.token;
      let st = {};
      try { st = (await call("menu_state")) || {}; } catch (e) {}
      if (t !== this.token) return;
      const items = [];
      if (playing()) items.push({ label: "Back to channels", key: "Esc", fn: () => App.stop() });
      if (playing()) items.push({ label: "Stretch picture (squeezed 4:3)", check: App.isStretched(),
                                  fn: () => App.toggleStretch() });
      items.push({ label: "Refresh channel list", fn: () => call("menu_action", "refresh") });
      items.push({ label: "Start on last channel", check: !!st.autoplay,
                   fn: () => call("menu_action", "autoplay") });
      items.push({ label: "Full screen", key: "F11", check: !!st.fullscreen,
                   fn: () => call("toggle_fullscreen") });
      items.push(null);
      items.push({ label: "Sign out", fn: () => call("menu_action", "signout") });
      items.push({ label: "Exit", fn: () => call("menu_action", "exit") });
      this.render(items, x, y);
    },
    render(items, x, y) {
      this.box.innerHTML = "";
      this.items = items.filter(Boolean);
      this.rows = [];
      items.forEach((it) => {
        if (!it) { const s = document.createElement("div"); s.className = "sep"; this.box.appendChild(s); return; }
        const r = document.createElement("div");
        r.className = "item";
        r.innerHTML = '<span class="ck"></span><span class="l"></span><span class="k"></span>';
        r.querySelector(".ck").textContent = it.check ? "✓" : "";
        r.querySelector(".l").textContent = it.label;
        r.querySelector(".k").textContent = it.key || "";
        const i = this.rows.length;
        r.addEventListener("mousemove", () => this.select(i));
        r.addEventListener("click", (e) => { e.stopPropagation(); this.choose(i); });
        this.box.appendChild(r);
        this.rows.push(r);
      });
      this.el.classList.add("open");
      this.open = true;
      const w = this.box.offsetWidth, h = this.box.offsetHeight;
      const W = window.innerWidth, H = window.innerHeight;
      if (x == null) { x = (W - w) / 2; y = H / 4; }
      this.box.style.left = Math.max(8, Math.min(x, W - w - 8)) + "px";
      this.box.style.top = Math.max(8, Math.min(y, H - h - 8)) + "px";
      this.select(0);
    },
    select(i) {
      this.idx = (i + this.rows.length) % this.rows.length;
      this.rows.forEach((r, k) => r.classList.toggle("sel", k === this.idx));
    },
    choose(i) {
      const it = this.items[i];
      this.close();
      if (it) it.fn();
    },
    close() { this.token++; this.open = false; this.el.classList.remove("open"); },
    key(action, repeat) {
      if (action === "up") this.select(this.idx - 1);
      else if (action === "down") this.select(this.idx + 1);
      else if (action === "ok" && !repeat) this.choose(this.idx);
      else if ((action === "back" || action === "menu") && !repeat) this.close();
    },
  };

  // ---------- keys
  const KEYS = {
    ArrowUp: "up", ArrowDown: "down", ArrowLeft: "left", ArrowRight: "right",
    Enter: "ok", " ": "ok", Escape: "back", Backspace: "back", BrowserBack: "back",
    PageUp: "chup", PageDown: "chdown", ChannelUp: "chup", ChannelDown: "chdown",
    MediaTrackPrevious: "chup", MediaTrackNext: "chdown",
    ContextMenu: "menu", F1: "menu", i: "info", I: "info", F11: "fullscreen", f: "fullscreen",
  };
  window.addEventListener("keydown", (e) => {
    if (e.ctrlKey || e.altKey || e.metaKey) return;
    let action = /^[0-9]$/.test(e.key) ? e.key : KEYS[e.key];
    if (!action || !window.App) return;
    e.preventDefault();
    e.stopPropagation();
    mouseIdle();
    if (Menu.open) { Menu.key(action, e.repeat); return; }
    if (e.repeat && ["ok", "back", "menu", "fullscreen"].includes(action)) return;
    if (action === "fullscreen") { call("toggle_fullscreen"); return; }
    if (action === "menu") { Menu.show(); return; }
    if (action === "info") { if (!playing()) return; action = "ok"; }
    if (!App.key(action) && action === "back") call("back");
  }, true);

  // ---------- mouse
  let idleTimer = 0;
  function mouseIdle() {
    clearTimeout(idleTimer);
    document.body.classList.add("mouse-idle");
    document.body.classList.remove("mouse-active");
  }
  function mouseActive() {
    document.body.classList.remove("mouse-idle");
    document.body.classList.add("mouse-active");
    clearTimeout(idleTimer);
    idleTimer = setTimeout(() => { if (!Menu.open) mouseIdle(); }, 2500);
  }

  function button(label, title, fn) {
    const b = document.createElement("button");
    b.className = "dbtn";
    b.textContent = label;
    b.title = title;
    b.addEventListener("click", (e) => { e.stopPropagation(); b.blur(); fn(e); });
    return b;
  }
  const menuAt = (e) => {
    const r = e.currentTarget.getBoundingClientRect();
    Menu.show(r.right - 260, r.bottom + 6);
  };

  document.addEventListener("DOMContentLoaded", () => {
    // Header: desktop key hints and buttons.
    const hint = document.querySelector("header .hint");
    if (hint) hint.textContent = "Enter play · PgUp/PgDn zap · Esc back · F11 full screen";
    const hb = document.createElement("div");
    hb.className = "dbtns";
    hb.append(button("⛶  Full screen", "Full screen (F11)", () => call("toggle_fullscreen")),
              button("☰  Menu", "Menu (F1 or right-click)", menuAt));
    document.querySelector("header").appendChild(hb);

    // Player: controls that show while the mouse moves.
    const ctl = document.createElement("div");
    ctl.id = "dctl";
    const left = document.createElement("div"), right = document.createElement("div");
    left.append(button("←  Channels", "Back to channels (Esc)", () => App.stop()),
                button("▲", "Previous channel (PgUp)", () => App.key("chup")),
                button("▼", "Next channel (PgDn)", () => App.key("chdown")));
    right.append(button("⛶", "Full screen (F11)", () => call("toggle_fullscreen")),
                 button("☰", "Menu (F1 or right-click)", menuAt));
    ctl.append(left, right);
    document.getElementById("player").appendChild(ctl);

    const video = document.getElementById("video");
    video.addEventListener("click", () => App.showOsd());
    video.addEventListener("dblclick", () => call("toggle_fullscreen"));

    // Menu overlay.
    Menu.el = document.createElement("div");
    Menu.el.id = "dmenu";
    Menu.box = document.createElement("div");
    Menu.box.className = "box";
    Menu.el.appendChild(Menu.box);
    Menu.el.addEventListener("mousedown", (e) => { if (e.target === Menu.el) Menu.close(); });
    Menu.el.addEventListener("contextmenu", (e) => { e.preventDefault(); Menu.close(); });
    document.body.appendChild(Menu.el);

    document.addEventListener("mousemove", mouseActive);
    document.addEventListener("contextmenu", (e) => {
      e.preventDefault();
      if (!Menu.open) Menu.show(e.clientX, e.clientY);
    });
    mouseActive();
  });
})();
