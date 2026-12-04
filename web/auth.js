// Sign-in for both pages. Wraps fetch so every /api call carries the session token;
// the server takes actor and role from the session, never from what the page sends.
(function () {
  const KEY = "chabagan.session";
  const read = () => { try { return JSON.parse(sessionStorage.getItem(KEY) || "null"); } catch (e) { return null; } };
  const write = v => { try { v ? sessionStorage.setItem(KEY, JSON.stringify(v)) : sessionStorage.removeItem(KEY); } catch (e) {} };
  let sess = read();
  const raw = window.fetch.bind(window);
  let waiters = [];

  const css = `
  #authwall{position:fixed;inset:0;z-index:50;display:none;align-items:center;justify-content:center;
    background:linear-gradient(135deg,#0f1f33 0%,#12324a 55%,#0b7a5a 100%);font-family:Inter,system-ui,Segoe UI,Arial,sans-serif}
  #authwall .box{background:#fff;border-radius:20px;box-shadow:0 20px 60px rgba(0,0,0,.35);padding:30px 30px 24px;width:min(360px,92vw)}
  #authwall .lg{display:flex;align-items:center;gap:10px;margin-bottom:6px}
  #authwall .lg span{width:40px;height:40px;border-radius:12px;display:grid;place-items:center;font-size:22px;
    background:linear-gradient(135deg,#12b886,#0b7a5a);color:#fff}
  #authwall h3{margin:0;font-size:18px;color:#0f1f33}
  #authwall p{margin:2px 0 18px;color:#5b6b7f;font-size:13px}
  #authwall label{display:block;font-size:12px;font-weight:600;color:#33475b;margin:10px 0 4px}
  #authwall input{width:100%;box-sizing:border-box;border:1px solid #d6dee8;border-radius:12px;padding:11px 12px;font-size:14px;outline:none}
  #authwall input:focus{border-color:#12b886;box-shadow:0 0 0 3px rgba(18,184,134,.18)}
  #authwall button{width:100%;margin-top:18px;border:0;border-radius:999px;padding:12px;font-weight:700;font-size:14px;color:#fff;
    cursor:pointer;background:linear-gradient(135deg,#12b886,#0b7a5a)}
  #authwall .err{color:#c92a2a;font-size:12.5px;min-height:18px;margin-top:10px}
  #authwall .foot{color:#8796a8;font-size:11.5px;margin-top:6px;text-align:center}
  #authchip{display:inline-flex;align-items:center;gap:8px;background:rgba(255,255,255,.12);color:#fff;border-radius:999px;
    padding:6px 8px 6px 12px;font-size:12.5px}
  #authchip b{font-weight:700} #authchip .r{background:#12b886;border-radius:999px;padding:2px 8px;font-size:11px}
  #authchip button{background:rgba(255,255,255,.18);color:#fff;border:0;border-radius:999px;padding:4px 10px;cursor:pointer;font-size:11.5px}`;

  function style() {
    if (document.getElementById("authcss")) return;
    const st = document.createElement("style"); st.id = "authcss"; st.textContent = css; document.head.appendChild(st);
  }
  function wall() {
    style();
    let w = document.getElementById("authwall");
    if (w) return w;
    w = document.createElement("div"); w.id = "authwall";
    w.innerHTML = `<form class="box" autocomplete="on">
      <div class="lg"><span>🍃</span><h3>CHA-BAGAN OPS AI</h3></div>
      <p>Sign in to the incident commander. Your role decides what you may approve.</p>
      <label for="au_u">Username</label><input id="au_u" name="username" autocomplete="username" required>
      <label for="au_p">Password</label><input id="au_p" name="password" type="password" autocomplete="current-password" required>
      <button type="submit">Sign in</button><div class="err" id="au_e"></div>
      <div class="foot">Passwords are stored only as salted PBKDF2 hashes · 5 wrong tries lock the account for 5 min</div></form>`;
    document.body.appendChild(w);
    w.querySelector("form").onsubmit = async ev => {
      ev.preventDefault();
      const e = document.getElementById("au_e"); e.textContent = "";
      const r = await raw("/api/auth/login", {method: "POST", headers: {"Content-Type": "application/json"},
        body: JSON.stringify({username: document.getElementById("au_u").value, password: document.getElementById("au_p").value})});
      const j = await r.json().catch(() => ({}));
      if (!r.ok) { e.textContent = (j.message || "sign-in failed") + (j.detail ? " (" + j.detail + ")" : ""); return; }
      sess = j; write(j); w.style.display = "none"; document.getElementById("au_p").value = "";
      apply(); const ws = waiters; waiters = []; ws.forEach(f => f());
    };
    return w;
  }
  function show() { const w = wall(); w.style.display = "flex"; setTimeout(() => document.getElementById("au_u").focus(), 30); }
  function waitLogin() { return new Promise(res => { waiters.push(res); show(); }); }

  function apply() {
    if (!sess) return;
    style();
    // the old free-text actor / role pickers now just show who is signed in
    const a = document.getElementById("actor"), r = document.getElementById("role");
    if (a) { a.value = sess.user; a.readOnly = true; a.style.display = "none"; }
    if (r) { if (![...r.options].some(o => o.value === sess.role)) r.add(new Option(sess.role, sess.role));
             r.value = sess.role; r.disabled = true; r.style.display = "none"; }
    document.querySelectorAll("label").forEach(l => { if (/^(Actor|Role)$/.test(l.textContent.trim())) l.style.display = "none"; });
    let chip = document.getElementById("authchip");
    if (!chip) {
      chip = document.createElement("span"); chip.id = "authchip";
      const host = (a && a.parentElement) || document.querySelector("header") || document.body;
      host.appendChild(chip);
    }
    chip.innerHTML = `👤 <b></b><span class="r"></span><button type="button">Sign out</button>`;
    chip.querySelector("b").textContent = sess.name || sess.user;
    chip.querySelector(".r").textContent = sess.role;
    chip.querySelector("button").onclick = async () => {
      try { await raw("/api/auth/logout", {method: "POST", headers: {Authorization: "Bearer " + sess.token}}); } catch (e) {}
      write(null); location.reload();
    };
  }

  window.fetch = async function (url, opts) {
    const u = typeof url === "string" ? url : url.url;
    if (!u.startsWith("/api/") || u === "/api/auth/login") return raw(url, opts);
    if (!sess) await waitLogin();
    const go = () => { const o = Object.assign({}, opts || {}); o.headers = Object.assign({}, o.headers || {}, {Authorization: "Bearer " + sess.token}); return raw(url, o); };
    let r = await go();
    if (r.status === 401) { write(null); sess = null; await waitLogin(); r = await go(); }
    return r;
  };
  document.addEventListener("DOMContentLoaded", () => { if (sess) apply(); else show(); });
})();
