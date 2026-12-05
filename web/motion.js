// Motion layer for both pages: cards rise in when the view really changes (not on every 4 s live refresh),
// numbers count up to their new value, the live service map shows traffic flowing, the sign-in types its tagline.
// Pure CSS + a MutationObserver; nothing here changes data. Respects "reduce motion".
(function () {
  const reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const css = `
  @keyframes mRise { from { opacity:0; transform:translateY(14px) scale(.985) } to { opacity:1; transform:none } }
  @keyframes mFlow { to { stroke-dashoffset:-32 } }
  @keyframes mGlow { 0%,100% { box-shadow:0 1px 2px rgba(16,24,40,.04),0 4px 16px rgba(16,24,40,.06) }
                     50% { box-shadow:0 0 0 3px rgba(224,59,59,.18),0 8px 24px rgba(224,59,59,.18) } }
  @keyframes mBg { 0% { background-position:0% 50% } 50% { background-position:100% 50% } 100% { background-position:0% 50% } }
  @keyframes mLeaf { 0% { transform:translateY(0) rotate(0) } 50% { transform:translateY(-14px) rotate(12deg) } 100% { transform:translateY(0) rotate(0) } }
  @keyframes mCaret { 50% { border-color:transparent } }
  .m-in { animation:mRise .55s cubic-bezier(.2,.8,.2,1) both }
  .m-pop { display:inline-block; animation:mRise .35s ease both }
  .card svg line { stroke-dasharray:10 6; animation:mFlow 1.1s linear infinite }
  .card svg line[stroke-width="5"] { animation-duration:.45s }
  .m-alert { animation:mGlow 1.6s ease-in-out infinite }
  #authwall { background-size:300% 300% !important; animation:mBg 14s ease infinite }
  #authwall .leaf { position:absolute; font-size:26px; opacity:.35; animation:mLeaf 6s ease-in-out infinite; pointer-events:none }
  #authwall .typed { border-right:2px solid #12b886; white-space:nowrap; overflow:hidden; animation:mCaret .8s step-end infinite }
  .inc, .sc, button { transition:transform .18s ease, box-shadow .18s ease, border-color .18s ease }
  .inc:hover, .sc:hover { transform:translateX(3px) }
  @media (prefers-reduced-motion: reduce) { .m-in, .m-pop, .card svg line, .m-alert, #authwall, #authwall .leaf { animation:none !important } }`;
  const st = document.createElement("style"); st.textContent = css; document.head.appendChild(st);
  if (reduce) return;

  // ---- cards rise in, staggered, only when the content really changed (new tab / new incident)
  const sig = root => [...root.querySelectorAll(":scope > .card h2, :scope > div > .card h2")].map(h => h.textContent.trim().slice(0, 40)).join("|")
                      + "#" + ((root.querySelector("h2") || {}).textContent || "");
  const last = new WeakMap();
  function riseCards(root) {
    const s = sig(root);
    if (last.get(root) === s) return;
    last.set(root, s);
    [...root.querySelectorAll(".card")].slice(0, 14).forEach((c, i) => {
      c.classList.remove("m-in"); void c.offsetWidth;
      c.style.animationDelay = (i * 55) + "ms"; c.classList.add("m-in");
    });
  }

  // ---- numbers count up from their previous value (kept per position, because the view is re-rendered)
  const prev = {}, mine = new WeakSet();
  const NUM = /^(\D*?)(-?\d[\d,]*\.?\d*)(.*)$/s;
  function countUp(root) {
    root.querySelectorAll(".kpi, .big").forEach((el, i) => {
      if (el.children.length || el.textContent.trim().length > 24) return;
      const txt = el.textContent.trim(), m = txt.match(NUM);
      const key = (root.id || "v") + i;
      if (!m) { prev[key] = null; return; }
      const [, pre, raw, post] = m, to = parseFloat(raw.replace(/,/g, ""));
      const dec = (raw.split(".")[1] || "").length, grouped = raw.includes(",");
      const from = prev[key] == null ? 0 : prev[key];
      prev[key] = to;
      if (from === to || !isFinite(to)) return;
      const fmt = v => grouped ? v.toLocaleString("en-IN", {minimumFractionDigits: dec, maximumFractionDigits: dec}) : v.toFixed(dec);
      mine.add(el);
      const t0 = performance.now(), dur = Math.min(900, 300 + Math.abs(to - from) * 2);
      (function step(t) {
        if (!el.isConnected) return;
        const p = Math.min(1, (t - t0) / dur), e = 1 - Math.pow(1 - p, 3);
        el.textContent = pre + fmt(from + (to - from) * e) + post;
        if (p < 1) requestAnimationFrame(step); else setTimeout(() => mine.delete(el), 0);
      })(t0);
    });
  }

  // ---- a card with a page alert or an open live incident glows softly
  function alerts(root) {
    root.querySelectorAll(".card").forEach(c => {
      const t = c.textContent;
      c.classList.toggle("m-alert", /AWAITING_APPROVAL|page alert fired/.test(t) && /PLATFORM REACTS|reacts by itself/i.test(t));
    });
  }

  function hook(root) {
    if (!root) return;
    let busy = false;
    const run = () => { busy = false; riseCards(root); countUp(root); alerts(root); };
    new MutationObserver(muts => {
      if (muts.every(m => mine.has(m.target))) return;          // our own count-up frames
      if (!busy) { busy = true; requestAnimationFrame(run); } })
      .observe(root, {childList: true, subtree: true});
    run();
  }

  // ---- sign-in: tagline types itself, leaves drift
  function signIn() {
    const w = document.getElementById("authwall");
    if (!w || w.dataset.m) return;
    w.dataset.m = "1";
    ["10%,18%", "82%,22%", "16%,78%", "86%,72%", "50%,8%"].forEach((p, i) => {
      const s = document.createElement("span"); s.className = "leaf"; s.textContent = "🍃";
      const [l, t] = p.split(","); s.style.left = l; s.style.top = t; s.style.animationDelay = (i * 0.9) + "s"; w.appendChild(s);
    });
    const p = w.querySelector("p"); if (!p) return;
    const full = "Detect → attribute → fix → verify. In real time.";
    const sub = document.createElement("div"); sub.className = "typed";
    sub.style.cssText = "color:#0b7a5a;font-weight:700;font-size:13px;margin:-8px 0 14px;width:0";
    p.after(sub);
    let k = 0;
    const tick = () => { sub.textContent = full.slice(0, ++k); sub.style.width = "auto"; if (k < full.length) setTimeout(tick, 38); };
    setTimeout(tick, 400);
  }

  document.addEventListener("DOMContentLoaded", () => {
    hook(document.getElementById("view"));
    hook(document.getElementById("detail"));
    hook(document.getElementById("scen"));
    new MutationObserver(signIn).observe(document.body, {childList: true});
    signIn();
  });
})();
