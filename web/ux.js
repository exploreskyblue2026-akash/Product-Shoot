// Small feedback between the person and the tool, on every page. Sized to the action:
//  quick actions (lock, save, toggle) -> the button itself shows "working" then a short tick;
//  long ones (image generation) -> the page shows a big "Generating…" panel with a timer (see .ux-gen).
// Nothing here changes what the tool does; it only shows what is happening.
(function () {
  const css = `
  @keyframes ux-spin{to{transform:rotate(360deg)}}
  @keyframes ux-shimmer{0%{background-position:-200% 0}100%{background-position:200% 0}}
  @keyframes ux-shake{0%,100%{transform:translateX(0)}25%{transform:translateX(-4px)}75%{transform:translateX(4px)}}
  @keyframes ux-in{from{opacity:0;transform:scale(.96)}to{opacity:1;transform:none}}
  @keyframes ux-pulse{0%,100%{box-shadow:0 0 0 0 rgba(46,124,246,.55)}50%{box-shadow:0 0 0 6px rgba(46,124,246,0)}}
  @keyframes ux-bar{from{transform:scaleX(1)}to{transform:scaleX(0)}}
  .btn,button{transition:transform .15s ease-out,box-shadow .15s ease-out,background-color .15s,border-color .15s,opacity .15s}
  .btn:not(:disabled):hover{transform:translateY(-1px)}
  .btn:not(:disabled):active,button:not(:disabled):active{transform:scale(.97)}
  .ux-busy{position:relative;pointer-events:none;color:transparent!important}
  .ux-busy>*{visibility:hidden}
  .ux-busy::after{content:"";position:absolute;left:50%;top:50%;width:14px;height:14px;margin:-7px 0 0 -7px;border-radius:50%;
    border:2px solid currentColor;border-color:var(--azure,#2e7cf6) var(--azure,#2e7cf6) transparent transparent;animation:ux-spin .7s linear infinite}
  .ux-done{position:relative;color:transparent!important}
  .ux-done>*{visibility:hidden}
  .ux-done::after{content:"✓ Done";position:absolute;inset:0;display:flex;align-items:center;justify-content:center;color:#16a34a;font-weight:700;font-size:12px}
  .ux-fail{animation:ux-shake .3s ease-in-out}
  img.ux-wait{background:linear-gradient(90deg,rgba(128,128,128,.12) 25%,rgba(128,128,128,.28) 50%,rgba(128,128,128,.12) 75%);background-size:200% 100%;animation:ux-shimmer 1.3s linear infinite}
  .ux-dragging{opacity:.75;transform:rotate(2deg) scale(1.03);box-shadow:0 12px 30px rgba(0,0,0,.35)}
  #zoom[style*="flex"] img{animation:ux-in .2s ease-out}
  #ux-net{position:fixed;left:16px;bottom:16px;z-index:9998;display:none;align-items:center;gap:8px;padding:8px 12px;border-radius:999px;
    font:600 13px/1.2 system-ui,sans-serif;background:#78350f;color:#fff;box-shadow:0 6px 20px rgba(0,0,0,.3)}
  #ux-net i{width:9px;height:9px;border-radius:50%;background:#f59e0b;animation:ux-pulse 1.4s infinite}
  #ux-net.ok{background:#14532d}#ux-net.ok i{background:#22c55e;animation:none}
  .toast{transition:opacity .2s ease-out,transform .2s ease-out}
  .toast .ux-tbar{position:absolute;left:0;right:0;bottom:0;height:3px;background:rgba(255,255,255,.45);transform-origin:left;border-radius:0 0 10px 10px}
  .toast .ux-act{margin-left:12px;background:none;border:1px solid currentColor;color:inherit;border-radius:6px;padding:2px 10px;font:inherit;font-weight:700;cursor:pointer;pointer-events:auto}
  .toast.ux-err{background:#7f1d1d!important;color:#fff!important}
  .toast.ux-good{background:#14532d!important;color:#fff!important}
  [data-copy]{cursor:copy}
  .ux-copied{position:relative}
  .ux-copied::after{content:"✓ Copied";position:absolute;left:50%;top:-26px;transform:translateX(-50%);background:#111;color:#fff;font:600 11px system-ui;padding:3px 7px;border-radius:6px;white-space:nowrap}
  /* big "generating" panel over a shot that is being (re)made */
  .ux-gen{position:absolute;inset:0;z-index:3;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:8px;text-align:center;padding:12px;
    background:rgba(8,12,24,.72);color:#fff;backdrop-filter:blur(2px);border-radius:inherit;animation:ux-in .2s ease-out}
  .ux-gen .ring{width:46px;height:46px;border-radius:50%;border:4px solid rgba(255,255,255,.25);border-top-color:#60a5fa;animation:ux-spin 1s linear infinite}
  .ux-gen.wait .ring{border-top-color:#fbbf24;animation-duration:2.2s}
  .ux-gen b{font-size:15px}.ux-gen small{font-size:12px;opacity:.85;max-width:240px}
  .ux-gen .t{font:700 13px ui-monospace,monospace;background:rgba(255,255,255,.12);padding:2px 8px;border-radius:999px}
  .ux-genning{animation:ux-pulse 1.6s infinite}
  @media (prefers-reduced-motion:reduce){*,*::before,*::after{animation-duration:.001ms!important;animation-iteration-count:1!important;transition-duration:.001ms!important}
    .ux-gen .ring,.ux-busy::after{animation:ux-spin 2s linear infinite!important}}`;
  const st = document.createElement("style"); st.textContent = css; document.head.appendChild(st);

  // ---------- plain-language messages
  function plain(m) {
    m = String(m == null ? "" : m);
    if (/Failed to fetch|NetworkError|Load failed|aborted/i.test(m)) return "Can't reach the server - it may be restarting. Try again in a moment.";
    if (/\b(502|503|504)\b|Bad Gateway|Service Unavailable|Gateway Time/i.test(m)) return "The server is busy or restarting - try again in a moment.";
    if (/\b402\b|insufficient|credit/i.test(m)) return "The image model account is out of credit - top up OpenRouter, then try again.";
    if (/\b429\b|rate.?limit|too many requests/i.test(m)) return "The image model is busy right now - try again in a minute.";
    if (/\b401\b|Sign in first/i.test(m)) return "Your sign-in has expired - please sign in again.";
    if (/\b403\b|Needs (editor|admin|owner) access/i.test(m)) return "Your account can't do this - ask an admin.";
    if (/^\s*\{?"?detail"?/.test(m) || /Internal Server Error|\b500\b/.test(m)) return "Something went wrong on the server. Try again; if it keeps happening, tell the admin.";
    return m;
  }
  const BAD = /Can't reach|busy or restarting|out of credit|busy right now|expired|can't do this|went wrong|error|failed|couldn't|could not|not found|needs? /i;
  const GOOD = /^✓|saved|locked|done|added|ready|copied|restored|\bmoved|now copies/i;

  // ---------- toasts: timer bar, pause while hovered, optional action button (Undo / Retry / Open)
  function upgradeToast() {
    const t = document.getElementById("toast"); if (!t) return;
    t.style.position = t.style.position || ""; if (getComputedStyle(t).position === "static") t.style.position = "fixed";
    window.toast = function (msg, opt) {
      opt = opt || {};
      const text = plain(msg), bad = opt.kind === "err" || (!opt.kind && BAD.test(text) && !GOOD.test(text)), good = opt.kind === "ok" || (!bad && GOOD.test(text));
      const ms = opt.ms || (opt.action ? 8000 : bad ? 6000 : 3200);
      t.innerHTML = ""; t.append(document.createTextNode(text));
      if (opt.action) { const b = document.createElement("button"); b.type = "button"; b.className = "ux-act"; b.textContent = opt.action;
        b.onclick = e => { e.stopPropagation(); hide(); try { opt.onAction && opt.onAction(); } catch (x) {} }; t.append(b); }
      const bar = document.createElement("span"); bar.className = "ux-tbar"; bar.style.animation = `ux-bar ${ms}ms linear forwards`; t.append(bar);
      t.classList.toggle("ux-err", bad); t.classList.toggle("ux-good", good);
      t.style.pointerEvents = "auto"; t.hidden = false; t.classList.add("on");
      let left = ms, started = Date.now();
      clearTimeout(t._ux); t._ux = setTimeout(hide, left);
      t.onmouseenter = () => { clearTimeout(t._ux); left -= Date.now() - started; bar.style.animationPlayState = "paused"; };
      t.onmouseleave = () => { started = Date.now(); bar.style.animationPlayState = "running"; clearTimeout(t._ux); t._ux = setTimeout(hide, Math.max(800, left)); };
      function hide() { t.classList.remove("on"); if (t.hasAttribute("hidden") || t.dataset.uxHid) t.hidden = true; t.style.pointerEvents = "none"; }
    };
    if (t.hasAttribute("hidden")) t.dataset.uxHid = "1";
  }

  // ---------- connection notice (only shows when something is wrong)
  const net = document.createElement("div"); net.id = "ux-net"; net.setAttribute("role", "status"); net.innerHTML = "<i></i><span>Reconnecting…</span>";
  let netDown = false, netTimer = null;
  function down() {
    if (netDown) return; netDown = true; net.className = ""; net.querySelector("span").textContent = "Server busy or restarting - reconnecting…"; net.style.display = "flex";
    clearInterval(netTimer);
    netTimer = setInterval(async () => {
      try { const r = await _fetch("/api/health", { cache: "no-store" }); if (r.ok) up(); } catch (e) {}
    }, 5000);
  }
  function up() {
    if (!netDown) return; netDown = false; clearInterval(netTimer);
    net.className = "ok"; net.querySelector("span").textContent = "Back online"; setTimeout(() => { if (!netDown) net.style.display = "none"; }, 2500);
  }

  // ---------- buttons: "working" while the request runs, then a short tick (or a shake if it failed)
  let lastBtn = null, lastAt = 0;
  document.addEventListener("click", e => {
    const b = e.target.closest("button,.btn"); if (!b || b.closest("#toast,#zoom,#ux-net")) return;
    lastBtn = b; lastAt = Date.now();
  }, true);
  const _fetch = window.fetch.bind(window);
  window.fetch = async function (input, init) {
    const method = ((init && init.method) || (input && input.method) || "GET").toUpperCase();
    const url = String((input && input.url) || input);
    let b = null;
    if (method !== "GET" && lastBtn && Date.now() - lastAt < 1500 && lastBtn.isConnected && !lastBtn.closest("dialog")) {
      b = lastBtn; lastBtn = null;
      if (b.offsetWidth > 0 && b.offsetWidth < 400) { b.classList.remove("ux-done", "ux-fail"); b.classList.add("ux-busy"); b.setAttribute("aria-busy", "true"); } else b = null;
    }
    try {
      const r = await _fetch(input, init);
      if ([502, 503, 504].includes(r.status) && !url.includes("/api/health")) down(); else if (r.ok || r.status < 500) up();
      if (b) finish(b, r.ok);
      return r;
    } catch (err) {
      if (!(err && err.name === "AbortError")) down();
      if (b) finish(b, false);
      throw err;
    }
  };
  function finish(b, ok) {
    b.classList.remove("ux-busy"); b.removeAttribute("aria-busy");
    if (!b.isConnected) return;
    if (ok) { b.classList.add("ux-done"); setTimeout(() => b.classList.remove("ux-done"), 900); }
    else { b.classList.add("ux-fail"); setTimeout(() => b.classList.remove("ux-fail"), 400); }
  }

  // ---------- images: grey shimmer until loaded
  function watchImg(img) {
    if (img.dataset.uxW) return; img.dataset.uxW = "1";
    if (img.complete && img.naturalWidth) return;
    img.classList.add("ux-wait");
  }
  document.addEventListener("load", e => { if (e.target.tagName === "IMG") e.target.classList.remove("ux-wait"); }, true);
  document.addEventListener("error", e => { if (e.target.tagName === "IMG") e.target.classList.remove("ux-wait"); }, true);

  // ---------- drag feel
  document.addEventListener("dragstart", e => { const d = e.target.closest && e.target.closest("[draggable=true]"); if (d) d.classList.add("ux-dragging"); }, true);
  document.addEventListener("dragend", e => { const d = e.target.closest && e.target.closest("[draggable=true]"); if (d) d.classList.remove("ux-dragging"); }, true);

  // ---------- copy: any element with data-copy="text"
  document.addEventListener("click", async e => {
    const c = e.target.closest("[data-copy]"); if (!c) return;
    e.preventDefault(); e.stopPropagation();
    try { await navigator.clipboard.writeText(c.dataset.copy); } catch (x) { return; }
    c.classList.add("ux-copied"); setTimeout(() => c.classList.remove("ux-copied"), 1200);
  }, true);

  // ---------- timers inside "generating" panels: <span class="t" data-since="ms">
  function fmt(s) { s = Math.max(0, Math.floor(s)); return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0"); }
  setInterval(() => { document.querySelectorAll("[data-since]").forEach(el => { el.textContent = fmt((Date.now() - +el.dataset.since) / 1000); }); }, 1000);
  // remember when this browser first saw a product/shot start generating, so the timer survives page refreshes
  window.uxSince = function (key) {
    try { const k = "uxs:" + key, v = sessionStorage.getItem(k); if (v) return +v; const n = Date.now(); sessionStorage.setItem(k, n); return n; } catch (e) { return Date.now(); }
  };
  window.uxSinceClear = function (key) { try { sessionStorage.removeItem("uxs:" + key); } catch (e) {} };
  // the panel itself: active = generating now, otherwise waiting its turn in the queue
  window.uxGenPanel = function (key, active, note) {
    const since = window.uxSince(key);
    return `<span class="ux-gen${active ? "" : " wait"}" role="status" aria-live="polite"><span class="ring" aria-hidden="true"></span>` +
      `<b>${active ? "Generating new image…" : "Waiting to start…"}</b>` +
      `<span class="t" data-since="${since}"></span>` +
      `<small>${note || (active ? "Usually 1-2 minutes. Please wait - you can work on other products meanwhile." : "Other images are being made first. It will start automatically.")}</small></span>`;
  };

  function scan(root) { (root.querySelectorAll ? root.querySelectorAll("img") : []).forEach(watchImg); }
  function boot() {
    document.body.appendChild(net); upgradeToast(); scan(document);
    new MutationObserver(ms => ms.forEach(m => m.addedNodes.forEach(n => { if (n.nodeType === 1) { if (n.tagName === "IMG") watchImg(n); else scan(n); } })))
      .observe(document.body, { childList: true, subtree: true });
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot); else boot();
})();
