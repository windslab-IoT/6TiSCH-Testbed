/* WiNDS Lab web UI (TiSCHLab portal). Plain JavaScript, no build step, no external resources.
 * All interaction goes through event delegation (data-act attributes) so the
 * page works under a strict Content-Security-Policy (no inline handlers). */
"use strict";
(() => {
  const $ = (s, el = document) => el.querySelector(s);
  const $$ = (s, el = document) => [...el.querySelectorAll(s)];
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const S = {
    me: null, nodes: new Map(), gateways: [], firmware: [], sel: new Set(), lastClick: null,
    progress: {}, ws: null, wsOk: false, logNodes: new Set(), logPaused: false, logFilter: null,
    logCount: 0, timer: null, page: "", deployments: new Set(),
  };
  const ACTION_LABEL = {
    flash: "Flash", verify: "Verify", erase: "Erase", reset: "Reset", halt: "Halt", resume: "Resume",
    reset_hold: "Hold reset", reset_release: "Release reset", power_off: "Power off", power_on: "Power on",
    power_cycle: "Power cycle", read_eui64: "Read EUI-64", serial_write: "Send line",
  };
  const FAMILY = { "cc2650-launchpad": "cc26x0", "cc26x2r1-launchpad": "cc26x2" };
  const FAMNAME = { cc26x0: "CC2650", cc26x2: "CC2652" };
  // Lab mark: a small mesh tree. Replace this string (or the favicon in index.html) with the lab's own logo.
  const LOGO = `<svg class="logo" viewBox="0 0 40 40" width="34" height="34" role="img" aria-label="WiNDS Lab">
    <rect width="40" height="40" rx="9" fill="#2A3F54"/>
    <g stroke="#7FA7E6" stroke-width="2.2" stroke-linecap="round"><path d="M20 10 L10.5 22 M20 10 L29.5 22 M10.5 22 L10.5 31 M29.5 22 L29.5 31 M29.5 22 L20 31"/></g>
    <circle cx="20" cy="10" r="4.4" fill="#57C08A"/><circle cx="10.5" cy="22" r="3.6" fill="#E8EEF3"/><circle cx="29.5" cy="22" r="3.6" fill="#E8EEF3"/>
    <circle cx="10.5" cy="31" r="3" fill="#E8EEF3"/><circle cx="20" cy="31" r="3" fill="#E8EEF3"/><circle cx="29.5" cy="31" r="3" fill="#E8EEF3"/></svg>`;

  // ------------------------------------------------------------------ helpers
  async function api(method, path, body, opts = {}) {
    const o = { method, headers: { "X-Requested-With": "tischlab" }, credentials: "same-origin" };
    if (body instanceof FormData) o.body = body;
    else if (body !== undefined) { o.headers["Content-Type"] = "application/json"; o.body = JSON.stringify(body); }
    const r = await fetch(path, o);
    if (r.status === 401 && !opts.quiet) { S.me = null; renderLogin(); throw new Error("Your session ended. Sign in again."); }
    const ct = r.headers.get("content-type") || "";
    const data = ct.includes("json") ? await r.json() : await r.text();
    if (!r.ok) throw new Error(errText(data, r.status));
    return data;
  }
  function errText(d, status) {
    const det = d && d.detail;
    if (typeof det === "string") return det;
    if (det && det.message) return det.message + (det.report ? ": " + (det.report.errors || []).join(" ") : "");
    if (Array.isArray(det)) return det.map((x) => `${x.msg}${x.loc ? " (" + x.loc.slice(1).join(".") + ")" : ""}`).join("; ");
    return `Request failed (HTTP ${status})`;
  }
  function toast(msg, kind = "ok", ms = 6000) {
    const t = document.createElement("div");
    t.className = `toast ${kind}`;
    t.textContent = msg;
    $("#toasts").appendChild(t);
    setTimeout(() => t.remove(), ms);
  }
  const pad = (n, w = 2) => String(n).padStart(w, "0");
  function fmtTime(ts, ms = false) {
    if (!ts) return "–";
    const d = new Date(ts * 1000);
    return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}${ms ? "." + pad(d.getMilliseconds(), 3) : ""}`;
  }
  function fmtDate(ts) {
    if (!ts) return "–";
    const d = new Date(ts * 1000);
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
  }
  function fmtDateS(ts) { return ts ? `${fmtDate(ts)}:${pad(new Date(ts * 1000).getSeconds())}` : "–"; }
  function fmtDur(s) {
    if (s == null) return "–";
    s = Math.round(s);
    if (s < 120) return `${s} s`;
    if (s < 7200) return `${Math.round(s / 60)} min`;
    return `${(s / 3600).toFixed(1)} h`;
  }
  function fmtBytes(n) { return n > 1048576 ? `${(n / 1048576).toFixed(1)} MB` : `${Math.round(n / 1024)} KB`; }
  function ranges(ids) {
    const a = [...ids].map(Number).sort((x, y) => x - y);
    const out = [];
    for (let i = 0; i < a.length; i++) {
      let j = i;
      while (j + 1 < a.length && a[j + 1] === a[j] + 1) j++;
      out.push(j > i ? `${a[i]}–${a[j]}` : `${a[i]}`);
      i = j;
    }
    return out.join(", ");
  }
  function parseNodes(text) {
    const out = new Set();
    for (const part of String(text).split(/[\s,]+/)) {
      if (!part) continue;
      const m = part.match(/^(\d+)\s*[-–]\s*(\d+)$/);
      if (m) for (let i = +m[1]; i <= +m[2]; i++) out.add(i);
      else if (/^\d+$/.test(part)) out.add(+part);
      else throw new Error(`"${part}" is not a node number or range`);
    }
    return [...out].sort((x, y) => x - y);
  }
  const isAdmin = () => S.me && S.me.role === "admin";
  const localInput = (ts) => { const d = new Date(ts * 1000); return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`; };

  function nodeState(n) {
    const l = n.live || {};
    if (!l.gateway_online) return ["offline", "Gateway offline"];
    if (l.busy) return ["busy", (ACTION_LABEL[l.busy] || l.busy) + "…"];
    if (l.power === "off") return ["off", "Powered off"];
    if (!l.present) return ["absent", "Not on USB"];
    if (l.error) return ["error", l.error];
    if (l.cpu === "halted") return ["halted", "Halted"];
    if (l.cpu === "reset") return ["held", "Held in reset"];
    if (l.cpu === "erased") return ["erased", "Flash erased"];
    if (!l.serial_open) return ["noserial", "Serial closed"];
    if (l.cpu !== "running") return ["idle", n.experiment ? `Experiment #${n.experiment}` : "Connected"];
    return ["running", n.experiment ? `Experiment #${n.experiment}` : "Running"];
  }
  const canUse = (n) => true;  // All devices free to use - auto-reserve after flashing

  // ------------------------------------------------------------------ data
  async function loadNodes() {
    const rows = await api("GET", "/api/nodes");
    S.nodes = new Map(rows.map((n) => [n.id, n]));
    for (const id of [...S.sel]) if (!S.nodes.has(id)) S.sel.delete(id);
  }
  async function loadGateways() { S.gateways = await api("GET", "/api/gateways"); }
  async function loadFirmware() { S.firmware = await api("GET", "/api/firmware"); }

  // ------------------------------------------------------------------ websocket
  function connectWS() {
    if (S.ws) return;
    const ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/api/ws`);
    S.ws = ws;
    ws.onopen = () => { S.wsOk = true; paintConn(); if (S.logNodes.size || (S.topoNodes && S.topoNodes.size)) subscribeLogs(); };
    ws.onclose = () => {
      S.ws = null; S.wsOk = false; paintConn();
      if (S.me) setTimeout(connectWS, 3000);
    };
    ws.onmessage = (m) => { try { onEvent(JSON.parse(m.data)); } catch (e) { console.error(e); } };
  }
  function paintConn() { const c = $("#conn"); if (c) c.className = "conn" + (S.wsOk ? " on" : ""); }
  function subscribeLogs() {
    if (S.ws && S.wsOk) S.ws.send(JSON.stringify({ op: "subscribe_logs", nodes: [...new Set([...S.logNodes, ...(S.topoNodes || [])])] }));
  }
  let refreshPending = null;
  function softRefresh() {
    if (refreshPending) return;
    refreshPending = setTimeout(async () => {
      refreshPending = null;
      try { await loadNodes(); if (S.page === "overview" || S.page === "nodes") route(); } catch (e) { /* ignore */ }
    }, 400);
  }
  function onEvent(ev) {
    if (window.WL) { if (ev.type === "log") WL.onLog(ev.node, ev.lines); else WL.onEvent(ev); }
    switch (ev.type) {
      case "node": {
        const n = S.nodes.get(ev.node);
        if (n) { n.live = Object.assign(n.live || {}, ev.state); paintCell(ev.node); }
        break;
      }
      case "progress": {
        S.progress[ev.node] = { stage: ev.stage, pct: ev.pct };
        paintCell(ev.node);
        break;
      }
      case "action": {
        if (ev.action === "flash") { delete S.progress[ev.node]; }
        const n = S.nodes.get(ev.node);
        if (n && ev.action === "flash") softRefresh(); else paintCell(ev.node);
        break;
      }
      case "deployment":
        if (S.deployments.has(ev.id)) {
          S.deployments.delete(ev.id);
          toast(`Deployment #${ev.id}: ${ev.ok} of ${ev.total} node(s) flashed` + (ev.ok < ev.total ? ". Open Nodes for the errors." : "."), ev.ok === ev.total ? "ok" : "err", 10000);
        }
        softRefresh();
        break;
      case "log": break;
      case "subscribed":
        if (ev.denied && ev.denied.length) toast(`No access to logs of node(s) ${ranges(ev.denied)}: reserve them first.`, "err");
        break;
      case "gateway": case "reservation": softRefresh(); break;
      case "experiment":
        if (S.page === "experiments" || S.page.startsWith("experiment/")) route();
        softRefresh();
        break;
      default: break;
    }
  }

  // ------------------------------------------------------------------ shell
  function renderLogin(msg) {
    if (S.ws) { S.me = null; S.ws.close(); }
    $("#root").innerHTML = `
      <div class="login"><form id="login-form">
        <img class="login-logo" src="/static/logo.png" alt="WiNDS Lab"><p class="muted">6TiSCH testbed. Sign in with your lab account.</p>
        <label>User name<input name="username" autocomplete="username" required autofocus></label>
        <label>Password<input name="password" type="password" autocomplete="current-password" required></label>
        <div class="actions"><button class="primary" type="submit">Sign in</button>
        <span class="muted small" id="login-msg">${esc(msg || "")}</span></div>
        <p class="small"><button type="button" class="link" data-act="show-forgot">Forgot password?</button></p>
        <p class="small" id="reg-link" hidden>New to the lab? <button type="button" class="link" data-act="show-register">Create an account</button></p>
      </form></div>`;
    api("GET", "/api/auth/options", undefined, { quiet: true }).then((o) => { S.reg = o; if (o.registration && $("#reg-link")) $("#reg-link").hidden = false; }).catch(() => {});
  }
  function renderForgot(msg) {
    $("#root").innerHTML = `
      <div class="login"><form id="forgot-form">
        <img class="login-logo" src="/static/logo.png" alt="WiNDS Lab"><h2 style="text-align:center;margin:0 0 8px">Forgot password</h2>
        <p class="muted">Enter your user name or the e-mail address on your account. We will send a reset link to that address.</p>
        <label>User name or e-mail<input name="identifier" required autofocus autocomplete="username"></label>
        <div class="actions"><button class="primary" type="submit">Send reset link</button><span class="muted small" id="login-msg">${esc(msg || "")}</span></div>
        <p class="small"><button type="button" class="link" data-act="show-login">Back to sign in</button></p>
      </form></div>`;
  }
  function renderReset(msg) {
    $("#root").innerHTML = `
      <div class="login"><form id="reset-form">
        <img class="login-logo" src="/static/logo.png" alt="WiNDS Lab"><h2 style="text-align:center;margin:0 0 8px">Choose a new password</h2>
        <label>New password (at least 8 characters)<input name="password" type="password" minlength="8" required autofocus autocomplete="new-password"></label>
        <label>Repeat password<input name="password2" type="password" minlength="8" required autocomplete="new-password"></label>
        <div class="actions"><button class="primary" type="submit">Set password</button><span class="muted small" id="login-msg">${esc(msg || "")}</span></div>
        <p class="small"><a href="/">Back to sign in</a></p>
      </form></div>`;
  }
  function renderRegister(msg) {
    $("#root").innerHTML = `
      <div class="login"><form id="register-form">
        <img class="login-logo" src="/static/logo.png" alt="WiNDS Lab"><h2 style="text-align:center;margin:0 0 8px">Create an account</h2>
        <p class="muted">Choose your own user name and password.${S.reg && S.reg.needs_code ? " You need the lab code from your supervisor or an administrator." : ""}</p>
        <label>User name (letters, digits, . _ -)<input name="username" autocomplete="username" required minlength="2" maxlength="32" pattern="[A-Za-z0-9_.\\-]{2,32}" autofocus></label>
        <label>Full name (optional)<input name="full_name" autocomplete="name" maxlength="100"></label>
        <label>E-mail (used if you forget your password)<input name="email" type="email" autocomplete="email" required maxlength="200"></label>
        <label>Password (at least 8 characters)<input name="password" type="password" autocomplete="new-password" required minlength="8"></label>
        <label>Repeat password<input name="password2" type="password" autocomplete="new-password" required minlength="8"></label>
        ${S.reg && S.reg.needs_code ? `<label>Lab code<input name="code" required autocomplete="off"></label>` : ""}
        <div class="actions"><button class="primary" type="submit">Create account</button>
        <span class="muted small" id="login-msg">${esc(msg || "")}</span></div>
        <p class="small"><button type="button" class="link" data-act="show-login">Back to sign in</button></p>
      </form></div>`;
  }
  const NAV = [["deploy", "🚀 Deploy"], ["topology", "🕸️ Topology"], ["logs", "📜 Live logs"], ["archive", "🗂️ Saved logs"], ["overview", "🧱 Node overview"], ["nodes", "🔌 Nodes"], ["firmware", "💾 Firmware"],
    ["account", "👤 Account"]];
  function renderShell() {
    const nav = [...NAV];
    if (isAdmin()) nav.splice(nav.length - 1, 0, ["admin", "Administration"]);
    $("#root").innerHTML = `
      <div class="app">
        <aside class="rail">
          <div class="brand"><img src="/static/logo.png" alt="WiNDS Lab"><small>WiNDS Lab - 6TiSCH Testbed</small></div>
          <nav>${nav.map(([k, v]) => `<a href="/${k}" data-nav="${k}">${v}</a>`).join("")}</nav>
          <div class="who"><span id="conn" class="conn"></span>Signed in as <b>${esc(S.me.username)}</b>
            <span class="muted">(${esc(S.me.role)})</span><br><button class="link" data-act="logout">Sign out</button></div>
        </aside>
        <main id="main"></main>
      </div>
      <div id="selbar"></div>`;
    paintConn();
  }

  // ------------------------------------------------------------------ router
  async function route() {
    if (!S.me) return;
    if (location.hash.startsWith("#/")) history.replaceState(null, "", "/" + location.hash.slice(2));
    const h = location.pathname.replace(/^\/+|\/+$/g, "") || "deploy";
    if (h === "index.html") { history.replaceState(null, "", "/deploy"); return route(); }
    S.page = h;
    clearInterval(S.timer);
    $$(".rail nav a").forEach((a) => a.classList.toggle("active", h === a.dataset.nav || h.startsWith(a.dataset.nav + "/") || h.startsWith(a.dataset.nav.replace(/s$/, "") + "/")));
    const main = $("#main");
    try {
      if (h === "deploy") await WL.deploy(main);
      else if (h === "overview") await pgOverview(main);
      else if (h === "nodes") await pgNodes(main);
      else if (h === "firmware") await pgFirmware(main);
      else if (h === "logs") await WL.logs(main);
      else if (h === "archive") await WL.archive(main);
      else if (h === "topology") await WL.topology(main);
      else if (h === "reservations") await pgReservations(main);
      else if (h === "experiments") await pgExperiments(main);
      else if (h === "experiments/new") await pgNewExperiment(main);
      else if (h.startsWith("experiment/")) await pgExperiment(main, +h.split("/")[1]);
      else if (h === "admin" && isAdmin()) await pgAdmin(main);
      else if (h === "account") await pgAccount(main);
      else main.innerHTML = `<p>Page not found. <a href="/overview">Go to the node overview</a>.</p>`;
    } catch (e) {
      main.innerHTML = `<div class="section"><h2>Could not load this page</h2><p>${esc(e.message)}</p></div>`;
    }
    paintSelbar();
  }

  // ------------------------------------------------------------------ topology (live)
  // The tree is built only from what the nodes print on their serial lines, arriving
  // through the same live log stream as the Live logs page:
  //   TB:BOOT ... lladdr=<16 hex> ... stats_s=<s>   -> which address belongs to which node
  //   TB:STAT ... assoc= coord= parent=<4 hex|-> rank= nbrs=
  // "parent" is the last two bytes of the parent's link-layer address. It is matched to
  // a testbed node through the lladdr of TB:BOOT lines and the EUI-64 stored in the inventory.
  const TOPO = {
    nodes: new Map(),      // testbed node id -> record
    short: new Map(),      // 4-hex short address -> Set of node ids
    events: [], seen: new Set(), seeded: new Set(),
    edgeKeys: new Set(), born: new Map(), hl: 0,
    pos: new Map(), target: new Map(), edges: [], dim: { w: 600, h: 200 },
    sel: null, raf: 0, timer: null, quiet: false,
  };
  const topoRec = (id) => {
    let r = TOPO.nodes.get(id);
    if (!r) {
      r = { id, assoc: 0, coord: 0, parentShort: null, parentNode: null, rank: null, nbrs: null,
            lastSeen: 0, statsS: 60, addr: null, seenAny: false, fwId: null };
      TOPO.nodes.set(id, r);
    }
    return r;
  };
  function topoRebuildShort() {
    TOPO.short = new Map();
    const add = (hex, id) => {
      if (!hex || hex.length < 4) return;
      const s = hex.slice(-4).toLowerCase();
      if (!TOPO.short.has(s)) TOPO.short.set(s, new Set());
      TOPO.short.get(s).add(id);
    };
    for (const n of S.nodes.values()) add(n.eui64, n.id);
    for (const r of TOPO.nodes.values()) add(r.addr, r.id);
  }
  function topoResolve(short) {
    if (!short) return null;
    const s = TOPO.short.get(short);
    return s && s.size === 1 ? [...s][0] : null;
  }
  const topoName = (short) => {
    if (!short) return "none";
    const id = topoResolve(short);
    if (id) return `node ${id}`;
    const s = TOPO.short.get(short);
    return s && s.size > 1 ? `ambiguous ${short}` : `unknown ${short}`;
  };
  function topoEvent(ts, text) {
    TOPO.events.push({ ts: ts || Date.now() / 1000, text });
    if (TOPO.events.length > 200) TOPO.events.splice(0, TOPO.events.length - 200);
  }
  function kvParse(text) {
    const o = {};
    for (const m of text.matchAll(/(\w+)=("[^"]*"|\S+)/g)) o[m[1]] = m[2].replace(/^"|"$/g, "");
    return o;
  }
  function topoIngestLine(id, ts, text) {
    const i = text.indexOf("TB:");
    if (i < 0) return false;
    const tag = text.slice(i + 3, i + 7);
    if (tag !== "BOOT" && tag !== "STAT" && tag !== "ROOT") {
      const r = TOPO.nodes.get(id);
      if (r) { r.lastSeen = Math.max(r.lastSeen, ts); r.seenAny = true; }
      return false;
    }
    const key = `${id}|${ts}|${text}`;
    if (TOPO.seen.has(key)) return false;
    TOPO.seen.add(key);
    if (TOPO.seen.size > 40000) TOPO.seen.clear();
    const r = topoRec(id);
    const kv = kvParse(text.slice(i));
    r.seenAny = true;
    r.lastSeen = Math.max(r.lastSeen, ts);
    if (tag === "BOOT") {
      if (kv.lladdr && /^[0-9a-fA-F]{16}$/.test(kv.lladdr)) { r.addr = kv.lladdr.toLowerCase(); topoRebuildShort(); }
      if (kv.stats_s && +kv.stats_s > 0) r.statsS = +kv.stats_s;
      r.fwId = kv.id ?? r.fwId;
      const was = r.assoc || r.parentShort;
      r.assoc = 0; r.parentShort = null; r.rank = null; r.nbrs = null;
      r.coord = kv.root_cfg === "1" ? 1 : 0;
      topoEvent(ts, was ? `Node ${id} rebooted` : `Node ${id} started`);
      if (r.coord) topoEvent(ts, `Node ${id} is the root`);
    } else if (tag === "ROOT") {
      if (!r.coord) topoEvent(ts, `Node ${id} became the root`);
      r.coord = 1;
    } else {
      const oldAssoc = r.assoc, oldParent = r.parentShort, oldCoord = r.coord;
      r.assoc = kv.assoc === "1" ? 1 : 0;
      r.coord = kv.coord === "1" ? 1 : 0;
      r.parentShort = kv.parent && kv.parent !== "-" ? kv.parent.toLowerCase() : null;
      r.rank = kv.rank != null && +kv.rank !== 65535 ? +kv.rank : null;
      r.nbrs = kv.nbrs != null ? +kv.nbrs : null;
      if (r.coord && !oldCoord) topoEvent(ts, `Node ${id} became the root`);
      else if (!r.coord) {
        if (r.assoc && !oldAssoc) topoEvent(ts, `Node ${id} joined the network, parent ${topoName(r.parentShort)}`);
        else if (!r.assoc && oldAssoc) topoEvent(ts, `Node ${id} left the network`);
        else if (r.assoc && oldParent !== r.parentShort) {
          topoEvent(ts, oldParent ? `Node ${id} changed parent: ${topoName(oldParent)} → ${topoName(r.parentShort)}`
                                  : `Node ${id} chose parent ${topoName(r.parentShort)}`);
        }
      }
    }
    return true;
  }
  function topoIngest(id, lines) {
    let changed = false;
    for (const [ts, text] of lines) if (topoIngestLine(id, ts, text)) changed = true;
    return changed;
  }

  // -- layout: roots on top, each joined node under its preferred parent; the rest in a bottom row
  function topoLayout() {
    const recs = [...TOPO.nodes.values()].filter((r) => r.seenAny);
    const byId = new Map(recs.map((r) => [r.id, r]));
    const kids = new Map();
    for (const r of recs) {
      r.parentNode = null;
      if (r.assoc && !r.coord) {
        const p = topoResolve(r.parentShort);
        if (p && p !== r.id && byId.has(p)) r.parentNode = p;
      }
      if (r.parentNode) { if (!kids.has(r.parentNode)) kids.set(r.parentNode, []); kids.get(r.parentNode).push(r.id); }
    }
    for (const a of kids.values()) a.sort((x, y) => x - y);
    const roots = recs.filter((r) => r.coord).map((r) => r.id).sort((a, b) => a - b);
    const placed = new Set(), cells = new Map(), edges = [];
    let leaf = 0, maxDepth = -1;
    const place = (id, depth) => {
      placed.add(id);
      maxDepth = Math.max(maxDepth, depth);
      const ks = (kids.get(id) || []).filter((k) => !placed.has(k));
      let x;
      if (!ks.length) x = leaf++;
      else {
        const xs = ks.map((k) => { edges.push([id, k]); return place(k, depth + 1); });
        x = (xs[0] + xs[xs.length - 1]) / 2;
      }
      cells.set(id, { x, row: depth });
      return x;
    };
    for (const id of roots) place(id, 0);
    const loose = recs.filter((r) => !placed.has(r.id)).map((r) => r.id).sort((a, b) => a - b);
    const floatRow = maxDepth + 1;
    loose.forEach((id, k) => cells.set(id, { x: k, row: floatRow, loose: true }));
    const DX = 92, DY = 100, PADX = 84, PADY = 46;
    const cols = Math.max(leaf, loose.length, 1);
    const target = new Map();
    for (const [id, c] of cells) target.set(id, { x: PADX + c.x * DX, y: PADY + c.row * DY + (c.loose && roots.length ? 18 : 0) });
    const rows = floatRow + (loose.length ? 1 : 0);
    return { target, edges, loose, roots, maxDepth,
             dim: { w: Math.max(560, PADX * 2 + (cols - 1) * DX), h: Math.max(220, PADY * 2 + Math.max(rows - 1, 0) * DY + 30) } };
  }
  function topoRelayout() {
    const L = topoLayout();
    const keys = new Set(L.edges.map(([p, c]) => `${p}>${c}`));
    const now = performance.now();
    for (const k of keys) {
      if (!TOPO.edgeKeys.has(k) && !TOPO.quiet) { TOPO.born.set(k, now); TOPO.hl = now + 2600; }
    }
    TOPO.edgeKeys = keys;
    for (const [id, t] of L.target) {
      if (!TOPO.pos.has(id)) {
        const rec = TOPO.nodes.get(id);
        const from = rec && rec.parentNode && TOPO.pos.get(rec.parentNode);
        TOPO.pos.set(id, from && !TOPO.quiet ? { x: from.x, y: from.y } : { x: t.x, y: t.y });
      }
    }
    for (const id of [...TOPO.pos.keys()]) if (!L.target.has(id)) TOPO.pos.delete(id);
    TOPO.target = L.target; TOPO.edges = L.edges; TOPO.dim = L.dim; TOPO.layout = L;
    topoKick();
    topoPaintSide();
  }
  function topoKick() { if (!TOPO.raf) TOPO.raf = requestAnimationFrame(topoFrame); }
  function topoFrame() {
    TOPO.raf = 0;
    if (S.page !== "topology" || !$("#topo-svg")) return;
    let moving = false;
    for (const [id, t] of TOPO.target) {
      const c = TOPO.pos.get(id);
      if (!c) continue;
      const dx = t.x - c.x, dy = t.y - c.y;
      if (Math.abs(dx) > 0.5 || Math.abs(dy) > 0.5) { c.x += dx * 0.2; c.y += dy * 0.2; moving = true; }
      else { c.x = t.x; c.y = t.y; }
    }
    topoDraw();
    if (moving || TOPO.hl > performance.now()) TOPO.raf = requestAnimationFrame(topoFrame);
  }
  function topoStale(r) { return Date.now() / 1000 - r.lastSeen > 3 * r.statsS + 10; }
  function topoDraw() {
    const box = $("#topo-svg");
    if (!box) return;
    const { w, h } = TOPO.dim;
    const now = performance.now();
    let edges = "", nodes = "";
    for (const [p, c] of TOPO.edges) {
      const a = TOPO.pos.get(p), b = TOPO.pos.get(c);
      if (!a || !b) continue;
      const fresh = now - (TOPO.born.get(`${p}>${c}`) || -1e9) < 2500;
      edges += `<line class="te${fresh ? " new" : ""}" x1="${a.x.toFixed(1)}" y1="${a.y.toFixed(1)}" x2="${b.x.toFixed(1)}" y2="${b.y.toFixed(1)}"/>`;
    }
    for (const [id, c] of TOPO.pos) {
      const r = TOPO.nodes.get(id);
      if (!r) continue;
      const cls = topoStale(r) ? "stale" : r.coord ? "root" : r.assoc ? "joined" : "down";
      nodes += `<g class="tn ${cls}${TOPO.sel === id ? " sel" : ""}" data-tn="${id}" transform="translate(${c.x.toFixed(1)} ${c.y.toFixed(1)})">
        <circle r="21"/><text class="id" y="5">${id}</text>
        ${r.rank != null ? `<text class="rk" y="38">rank ${r.rank}</text>` : ""}</g>`;
    }
    const lv = TOPO.layout;
    let marks = "";
    if (lv && lv.roots.length) {
      for (let d = 0; d <= lv.maxDepth; d++) marks += `<text class="lv" x="8" y="${46 + d * 100 + 4}">${d === 0 ? "root" : "hop " + d}</text>`;
    }
    if (lv && lv.loose.length) marks += `<text class="lv" x="8" y="${46 + (lv.maxDepth + 1) * 100 + (lv.roots.length ? 18 : 0) - 30}">not in the tree</text>`;
    box.innerHTML = `<svg viewBox="0 0 ${w} ${h}" role="img" aria-label="Network topology" preserveAspectRatio="xMidYMin meet">${marks}${edges}${nodes}</svg>`;
  }
  function topoPaintSide() {
    const sum = $("#topo-sum");
    if (!sum) return;
    const recs = [...TOPO.nodes.values()].filter((r) => r.seenAny);
    const inTree = recs.filter((r) => r.coord || r.parentNode).length;
    const silent = [...(S.topoNodes || [])].filter((id) => !(TOPO.nodes.get(id) || {}).seenAny).sort((a, b) => a - b);
    const hasRoot = recs.some((r) => r.coord);
    sum.textContent = `${inTree} of ${recs.length} reporting node(s) in the tree` + (hasRoot ? "" : " · no root seen yet");
    const hint = $("#topo-hint");
    if (hint) {
      const msgs = [];
      if (!(S.topoNodes && S.topoNodes.size)) msgs.push("No nodes you can read. Reserve nodes first, or sign in as an administrator.");
      else if (!recs.length) msgs.push("Waiting for the first TB:BOOT or TB:STAT line from the nodes. They print TB:STAT every few seconds to a minute, depending on how the firmware was built.");
      else if (!hasRoot) msgs.push("No root node has reported yet. Flash the root image on one node.");
      if (silent.length && recs.length) msgs.push(`No data yet from node(s) ${ranges(silent)}.`);
      const amb = [...TOPO.short.values()].some((s) => s.size > 1);
      if (amb) msgs.push("Two nodes share the same last two address bytes, so some parents cannot be resolved.");
      const unres = recs.filter((r) => r.assoc && !r.coord && r.parentShort && !r.parentNode).map((r) => r.id);
      if (unres.length) msgs.push(`Node(s) ${ranges(unres)} report a parent whose address is not known yet. Press EUI-64 on the Node wall for all nodes.`);
      hint.innerHTML = msgs.map((m) => `<p class="muted small">${esc(m)}</p>`).join("");
    }
    const ev = $("#topo-events");
    if (ev) {
      const list = TOPO.events.slice(-14).reverse();
      ev.innerHTML = list.length ? list.map((e) => `<div class="tev"><span class="t">${fmtTime(e.ts)}</span> ${esc(e.text)}</div>`).join("")
                                 : `<p class="muted small">Nothing yet.</p>`;
    }
    const d = $("#topo-detail");
    if (d) {
      const r = TOPO.sel && TOPO.nodes.get(TOPO.sel);
      if (!r) d.innerHTML = `<p class="muted small">Click a node.</p>`;
      else {
        const kidsN = [...TOPO.nodes.values()].filter((x) => x.parentNode === r.id).map((x) => x.id);
        const state = topoStale(r) ? "no data lately" : r.coord ? "root" : r.assoc ? "joined" : "not joined";
        d.innerHTML = `<dl class="kv"><dt>Node</dt><dd>${r.id}</dd><dt>State</dt><dd>${state}</dd>
          <dt>Parent</dt><dd>${r.coord ? "(root)" : esc(topoName(r.parentShort))}</dd>
          <dt>Rank</dt><dd>${r.rank ?? "–"}</dd><dt>Neighbours</dt><dd>${r.nbrs ?? "–"}</dd>
          <dt>Children</dt><dd>${kidsN.length ? kidsN.join(", ") : "none"}</dd>
          <dt>Address</dt><dd class="mono">${esc(r.addr || (S.nodes.get(r.id) || {}).eui64 || "unknown")}</dd>
          <dt>Last line</dt><dd>${fmtTime(r.lastSeen)}</dd></dl>`;
      }
    }
  }
  async function topoSeed(ids) {
    const fresh = ids.filter((id) => !TOPO.seeded.has(id));
    for (const id of fresh) TOPO.seeded.add(id);
    const all = [];
    await Promise.all(fresh.map(async (id) => {
      try { for (const [ts, text] of await api("GET", `/api/nodes/${id}/logs?n=2000`)) if (text.includes("TB:")) all.push([ts, id, text]); }
      catch (e) { /* no access or gateway offline: the live stream still works */ }
    }));
    all.sort((a, b) => a[0] - b[0]);
    TOPO.quiet = true;
    for (const [ts, id, text] of all) topoIngestLine(id, ts, text);
    TOPO.quiet = false;
  }
  async function pgTopology(main) {
    await loadNodes();
    const usable = [...S.nodes.values()].filter(canUse);
    S.topoNodes = new Set(usable.map((n) => n.id));
    main.innerHTML = `<div class="page-head"><h1>Topology</h1><span class="muted" id="topo-sum"></span><span class="grow"></span>
        <button id="topo-reset">Clear view</button></div>
      <div class="cols topo">
        <div class="section"><div id="topo-svg" class="topo-svg"></div>
          <div class="topo-legend"><span class="k root"></span>root <span class="k joined"></span>joined <span class="k down"></span>not joined <span class="k stale"></span>no data lately</div>
          <div id="topo-hint"></div></div>
        <div class="section"><h2>Node</h2><div id="topo-detail"></div><h2 style="margin-top:18px">Changes</h2><div id="topo-events"></div></div>
        <div class="section"><h2>📊 Log File Metrics Keywords</h2>
          <div style="font-size:12px;line-height:1.6;color:#566571;">
            <p style="margin:0 0 10px;"><b>Following words should be present in your log file to get metrics:</b></p>
            <p style="margin:0 0 8px;"><b>PDR (Packet Delivery Ratio):</b><br><code>tx, rx, send, received, seq, ACK, packet_id, forward</code></p>
            <p style="margin:0 0 8px;"><b>RDC (Radio Duty Cycle):</b><br><code>radio_on, radio_off, duty, on_time, off_time, channel, active</code></p>
            <p style="margin:0 0 8px;"><b>Throughput:</b><br><code>bytes, payload, bps, rate, data, transfer, size</code></p>
            <p style="margin:0 0 8px;"><b>Latency/Delay:</b><br><code>delay, latency, timestamp, ts, time, duration, hop</code></p>
            <p style="margin:0 0 8px;"><b>Queue Loss:</b><br><code>dropped, lost, overflow, queue, discard, fail, error</code></p>
            <p style="margin:0;"><b>RSSI/Link Quality:</b><br><code>rssi, signal, strength, lqi, etx, power, dBm</code></p>
          </div>
        </div>
      </div>`;
    subscribeLogs();
    topoRebuildShort();
    await topoSeed([...S.topoNodes]);
    topoRebuildShort();
    topoRelayout();
    $("#topo-svg").onclick = (e) => {
      const g = e.target.closest("[data-tn]");
      TOPO.sel = g ? +g.dataset.tn : null;
      topoPaintSide(); topoDraw();
    };
    $("#topo-reset").onclick = async () => {
      TOPO.nodes.clear(); TOPO.events = []; TOPO.seen.clear(); TOPO.seeded.clear(); TOPO.pos.clear();
      TOPO.edgeKeys = new Set(); TOPO.sel = null;
      await topoSeed([...S.topoNodes]); topoRebuildShort(); topoRelayout();
    };
    S.timer = setInterval(() => { if (S.page === "topology") { topoDraw(); topoPaintSide(); } }, 5000);
  }
  function topoOnLog(node, lines) {
    if (!S.topoNodes || !S.topoNodes.has(node)) return;
    if (topoIngest(node, lines) && S.page === "topology") topoRelayout();
  }

  // ------------------------------------------------------------------ node wall
  function cellHTML(n) {
    if (!n) return `<div class="cell empty" aria-hidden="true"></div>`;
    const [st, label] = nodeState(n);
    const p = S.progress[n.id];
    const cls = ["cell", `s-${st}`, S.sel.has(n.id) ? "sel" : ""].join(" ");
    const deviceId = n.eui64 || n.probe_serial || `Node ${n.id}`;
    const title = `Device: ${deviceId}\nNode: ${n.id} · ${n.board_name}\nProbe: ${n.probe_serial} on ${n.gateway_id} port ${n.hub_port ?? "?"}\n` +
      `EUI-64: ${n.eui64 || "unknown"}\nState: ${label}\nFirmware: ${n.fw_name || "unknown"}`;
    return `<button class="${cls}" data-act="cell" data-node="${n.id}" title="${esc(title)}" aria-pressed="${S.sel.has(n.id)}">
      <span class="nid">${esc(deviceId.substring(-4))}</span>
      <span class="st">${esc(p ? `${p.stage}${p.pct != null ? " " + p.pct + "%" : ""}` : label)}</span>
      <span class="fw">${esc(n.fw_name || (n.board === "cc26x2r1-launchpad" ? "CC2652R1" : "CC2650"))}</span>
      ${p && p.pct != null ? `<span class="bar"><i style="width:${Math.min(100, p.pct)}%"></i></span>` : ""}</button>`;
  }
  function paintCell(id) {
    const el = $(`.cell[data-node="${id}"]`);
    if (el) el.outerHTML = cellHTML(S.nodes.get(id));
  }
  function wallHTML() {
    const gws = S.gateways.length ? S.gateways.map((g) => g.id) : [...new Set([...S.nodes.values()].map((n) => n.gateway_id))].sort();
    const byGwPort = {};
    let ports = 0;
    for (const n of S.nodes.values()) {
      const key = `${n.gateway_id}:${n.hub_port ?? "unassigned"}`;
      (byGwPort[key] = byGwPort[key] || []).push(n);
    }
    for (const g of gws) {
      for (let p = 1; p <= 5; p++) {
        const key = `${g}:${p}`;
        const list = (byGwPort[key] || []).sort((a, b) => a.id - b.id);
        byGwPort[key] = list;
        ports = Math.max(ports, 5);
      }
    }
    if (!gws.length) return `<p class="muted">No gateways yet. An administrator registers gateways and assigns probes under Administration.</p>`;
    const gwInfo = Object.fromEntries(S.gateways.map((g) => [g.id, g]));
    let html = `<div class="wall" style="grid-template-columns: 48px repeat(${gws.length}, 132px)">`;
    html += `<div class="axis" title="USB hub port">port</div>`;
    for (const g of gws) {
      const gi = gwInfo[g] || {};
      html += `<button class="gwhead" data-act="gwsel" data-gw="${esc(g)}" title="Select all nodes of ${esc(g)}">
        <span class="name"><span class="conn ${gi.online ? "on" : ""}"></span>${esc(g)}</span>
        <span class="sub">${esc(gi.location || gi.name || "")}</span></button>`;
    }
    for (let p = 1; p <= ports; p++) {
      html += `<div class="axis num">${p}</div>`;
      for (const g of gws) {
        const key = `${g}:${p}`;
        const list = byGwPort[key] || [];
        html += `<div class="port-cell">${list.map((n) => cellHTML(n)).join("")}${list.length === 0 ? cellHTML(null) : ""}</div>`;
      }
    }
    return html + "</div>";
  }
  const LEGEND = `<div class="legend">
    <span><i style="--st:var(--green)"></i>Running</span>
    <span><i style="--st:#9FC7B0"></i>Connected, state not yet known</span>
    <span><i style="--st:var(--blue)"></i>Busy (flashing, resetting…)</span>
    <span><i style="--st:var(--amber)"></i>Halted</span>
    <span><i style="--st:var(--violet)"></i>Held in reset</span>
    <span><i style="--st:var(--red)"></i>Last action failed</span>
    <span><i style="--st:var(--off)"></i>Off, absent or erased</span>
    <span><i class="fill" style="background:var(--mine)"></i>Reserved by you</span>
    <span><i class="fill" style="background:repeating-linear-gradient(135deg,#fff 0 3px,#E4E8E1 3px 6px)"></i>Reserved by someone else</span>
  </div>`;

  async function pgOverview(main) {
    await Promise.all([loadNodes(), loadGateways()]);
    const all = [...S.nodes.values()];
    const run = all.filter((n) => nodeState(n)[0] === "running").length;
    const mine = all.filter((n) => n.mine).length;
    const online = S.gateways.filter((g) => g.online).length;
    main.innerHTML = `
      <div class="page-head"><h1>Node overview</h1>
        <span class="muted"><span class="num">${run}</span> of ${all.length} nodes running · ${online} of ${S.gateways.length} gateways online · ${mine} reserved by you</span>
        <span class="grow"></span>
        <button data-act="sel-mine">Select my nodes</button><button data-act="sel-none">Clear selection</button></div>
      <div class="section"><p class="muted small"><b>1.</b> Click the nodes you want (shift-click for a range, a gateway name for its whole column). <b>2.</b> Press <b>Flash…</b>, choose which node is the root and which are children. Free nodes are reserved for you automatically, and each tile shows who is using it.</p>
        <div class="wall-wrap" id="wall">${wallHTML()}</div>${LEGEND}</div>
      <div class="cols">
        <div class="section"><h2>Who is using which nodes</h2><div id="ov-res">Loading…</div></div>
        <div class="section"><h2>Recent activity</h2><div id="ov-act">Loading…</div></div>
      </div>`;
    const [res, evs] = await Promise.all([api("GET", "/api/reservations"), api("GET", "/api/events?limit=12")]);
    const act = res.filter((r) => r.status === "active");
    $("#ov-res").innerHTML = act.length ? `<table><tr><th>User</th><th>Nodes</th><th>Until</th><th></th></tr>${act.map((r) =>
      `<tr><td><b>${esc(r.username || "")}</b>${r.user_id === S.me.id ? " (you)" : ""}</td><td>${ranges(r.nodes)}</td><td>${fmtDate(r.end_ts)}</td>
      <td>${r.user_id === S.me.id || isAdmin() ? `<button data-act="release-res" data-nodes="${esc(JSON.stringify(r.nodes))}">Release</button>` : ""}</td></tr>`).join("")}</table>`
      : `<p class="muted">No node is in use. Select nodes above and press Flash; they are reserved for you automatically.</p>`;
    $("#ov-act").innerHTML = evs.length ? `<table>${evs.map((e) => `<tr><td class="muted small">${fmtTime(e.ts)}</td><td>${esc(e.message)}</td></tr>`).join("")}</table>`
      : `<p class="muted">Nothing yet.</p>`;
  }

  // ------------------------------------------------------------------ selection bar + node actions
  function paintSelbar() {
    const bar = $("#selbar");
    if (!bar) return;
    const show = S.sel.size && (S.page === "overview" || S.page === "nodes");
    if (!show) { bar.innerHTML = ""; return; }
    const btn = ([a, t]) => `<button data-act="nodeact" data-action="${a}">${t}</button>`;
    const g = (label, items) => `<span class="glabel">${label}</span><span class="grp">${items.map(btn).join("")}</span>`;
    bar.innerHTML = `<div class="selbar" role="toolbar" aria-label="Actions for selected nodes">
      <span class="count">${S.sel.size} node${S.sel.size > 1 ? "s" : ""}: ${ranges(S.sel)}</span>
      <span class="grp">${[["flash", "Flash…"], ["reset", "Reset"], ["logs", "Logs"], ["release", "Release"]].map(btn).join("")}</span>
      <button class="link" data-act="more">${S.more ? "Fewer options" : "More options"}</button>
      ${S.more ? g("Program", [["verify", "Verify…"], ["erase", "Erase"]]) +
        g("Run", [["halt", "Halt"], ["resume", "Resume"], ["reset_hold", "Hold reset"], ["reset_release", "Release reset"]]) +
        g("Power", [["power_off", "Off"], ["power_on", "On"], ["power_cycle", "Cycle"]]) +
        g("Node", [["serial_write", "Send line…"], ["read_eui64", "EUI-64"]]) : ""}
      <button class="link" data-act="sel-none">Clear</button></div>`;
  }
  async function runAction(action, nodes, args = {}) {
    toast(`${ACTION_LABEL[action]}: ${nodes.length} node(s)…`, "info", 2500);
    try {
      const r = await api("POST", "/api/nodes/actions", { action, nodes, args });
      const bad = r.results.filter((x) => !x.ok);
      if (bad.length) toast(`${ACTION_LABEL[action]} failed on ${bad.map((b) => `node ${b.node}: ${b.error}`).join("; ")}`, "err", 12000);
      const good = r.results.filter((x) => x.ok);
      if (good.length) {
        const extra = action === "read_eui64" ? " – " + good.map((x) => `${x.node}: ${x.data.eui64}`).join(", ") : "";
        toast(`${ACTION_LABEL[action]} done on node(s) ${ranges(good.map((x) => x.node))}${extra}`);
      }
      softRefresh();
      return r;
    } catch (e) { toast(e.message, "err", 10000); }
  }
  function dialog(title, bodyHTML, okLabel, onOk) {
    const d = $("#dlg");
    d.innerHTML = `<form method="dialog" id="dlg-form"><div class="dh"><h2 style="margin:0">${esc(title)}</h2></div>
      <div class="db">${bodyHTML}</div><div class="df"><button value="cancel" formnovalidate>${okLabel ? "Cancel" : "Close"}</button>
      ${okLabel ? `<button class="primary" value="ok">${esc(okLabel)}</button>` : ""}</div></form>`;
    $("#dlg-form").onsubmit = async (e) => {
      if (e.submitter && e.submitter.value === "cancel") return;
      e.preventDefault();
      try { if (await onOk(new FormData(e.target), d) !== false) d.close(); } catch (err) { toast(err.message, "err", 10000); }
    };
    d.showModal();
    return d;
  }
  function fwOptions(family, selected) {
    const list = S.firmware.filter((f) => f.family === family);
    if (!list.length) return `<option value="">No ${family} firmware uploaded yet</option>`;
    return list.map((f) => `<option value="${f.id}" ${f.id === selected ? "selected" : ""}>#${f.id} ${esc(f.name)} (${f.format}, ${esc(f.owner || "")})</option>`).join("");
  }
  function guessFw(family, role) {
    const list = S.firmware.filter((f) => f.family === family);
    const isRoot = (f) => /root|border|\bbr\b/i.test(f.name);
    const hit = role === "root" ? list.find(isRoot) : (list.find((f) => !isRoot(f) && /child|leaf|node/i.test(f.name)) || list.find((f) => !isRoot(f)));
    return hit ? hit.id : undefined;
  }
  async function flashUI(nodes) {
    await Promise.all([loadFirmware(), loadNodes()]);
    const sel = nodes.map((i) => S.nodes.get(i)).filter(Boolean).sort((a, b) => a.id - b.id);
    const taken = sel.filter((n) => n.reserved_by && !n.mine);
    if (taken.length) {
      toast(`In use: ${taken.map((n) => `node ${n.id} (${n.reserved_by})`).join(", ")}. Choose other nodes, or ask them to release.`, "err", 9000);
      return;
    }
    const fams = [...new Set(sel.map((n) => FAMILY[n.board]))];
    const rows = sel.map((n) => `<tr><td><b>${n.id}</b></td><td>${esc(n.board_name)}</td>
      <td class="muted small">${n.mine ? "reserved by you" : "free, reserved for you"}</td>
      <td><select name="role_${n.id}" data-role aria-label="Role of node ${n.id}"><option value="child">Child</option><option value="root">Root</option></select></td></tr>`).join("");
    const fwSel = fams.map((f) => ["root", "child"].map((role) =>
      `<label data-fw="${role}" data-fam="${f}">${role === "root" ? "Root" : "Child"} firmware${fams.length > 1 ? ` for ${FAMNAME[f]} nodes` : ""}
        <select name="${role}_${f}" required>${fwOptions(f, guessFw(f, role))}</select></label>`).join("")).join("");
    const d = dialog("Flash nodes", `<table class="flash-nodes"><tr><th>Node</th><th>Board</th><th></th><th>Role</th></tr>${rows}</table>
      <p class="muted small">Only one node should be the root. Everything else is a child.</p>${fwSel}
      <label>Keep these nodes reserved for <select name="hours"><option value="2">2 hours</option><option value="4" selected>4 hours</option>
        <option value="8">8 hours</option><option value="24">1 day</option></select></label>`, "Flash", async (fd) => {
      const role = {};
      const roots = [];
      for (const n of sel) { role[n.id] = fd.get(`role_${n.id}`); if (role[n.id] === "root") roots.push(n.id); }
      if (roots.length > 1) throw new Error("Choose only one root node. A network has a single root.");
      const assignments = {};
      for (const n of sel) {
        const v = +fd.get(`${role[n.id]}_${FAMILY[n.board]}`);
        if (!v) throw new Error(`No ${role[n.id]} firmware for ${FAMNAME[FAMILY[n.board]]} nodes. Upload one on the Firmware page.`);
        assignments[n.id] = v;
      }
      const need = sel.filter((n) => !n.mine).map((n) => n.id);
      if (need.length) {
        const r = await api("POST", "/api/reservations", { nodes: need, duration_minutes: +fd.get("hours") * 60, purpose: "Flash from node overview" });
        toast(`Node(s) ${ranges(need)} reserved for you until ${fmtDate(r.end_ts)}.`, "info");
      }
      const r = await api("POST", "/api/deployments", { assignments, verify: true, reset: true, erase_all: false });
      S.deployments.add(r.id);
      toast(`Flashing ${r.nodes} node(s). Progress shows on the tiles.`, "info");
      softRefresh();
    });
    const sync = () => {
      for (const lab of d.querySelectorAll("label[data-fw]")) {
        const used = sel.some((n) => FAMILY[n.board] === lab.dataset.fam && d.querySelector(`[name=role_${n.id}]`).value === lab.dataset.fw);
        lab.hidden = !used;
        lab.querySelector("select").disabled = !used;
      }
    };
    d.querySelectorAll("[data-role]").forEach((el) => el.addEventListener("change", sync));
    sync();
  }
  async function releaseUI(nodes) {
    await loadNodes();
    const rids = [...new Set(nodes.map((i) => S.nodes.get(i)).filter((n) => n && n.reservation_id && (n.mine || isAdmin())).map((n) => n.reservation_id))];
    if (!rids.length) { toast("None of the selected nodes is reserved by you.", "err", 6000); return; }
    const res = (await api("GET", "/api/reservations")).filter((r) => rids.includes(r.id));
    dialog("Release nodes?", `<p>${res.map((r) => `Node(s) ${ranges(r.nodes)} (${esc(r.username || "")})`).join("; ")} will be free for other users.</p>`, "Release", async () => {
      for (const r of res) await api("DELETE", `/api/reservations/${r.id}`);
      toast("Released.");
      softRefresh();
    });
  }
  async function nodeActionUI(action) {
    const nodes = [...S.sel];
    if (action === "flash") { await flashUI(nodes); return; }
    if (action === "release") { await releaseUI(nodes); return; }
    const sel = nodes.map((i) => S.nodes.get(i));
    const denied = sel.filter((n) => !canUse(n)).map((n) => n.id);
    if (denied.length && action !== "reserve" && action !== "logs") {
      toast(`Node(s) ${ranges(denied)} are not reserved by you. Flash them first and they are reserved for you automatically.`, "err", 8000);
      return;
    }
    const fams = [...new Set(sel.map((n) => FAMILY[n.board]))];
    if (action === "flash" || action === "verify") {
      await loadFirmware();
      const famSel = fams.map((f) => `<label>Firmware for ${f === "cc26x0" ? "CC2650" : "CC2652"} nodes (${ranges(sel.filter((n) => FAMILY[n.board] === f).map((n) => n.id))})
        <select name="fw_${f}" required>${fwOptions(f)}</select></label>`).join("");
      const opts = action === "flash" ? `<label class="check"><input type="checkbox" name="verify" checked> Verify after programming</label>
        <label class="check"><input type="checkbox" name="reset" checked> Reset and start the firmware</label>
        <label class="check"><input type="checkbox" name="erase_all"> Erase the whole flash first</label>` : "";
      dialog(action === "flash" ? "Flash firmware" : "Verify node flash", famSel + opts, action === "flash" ? "Flash" : "Verify", async (fd) => {
        if (action === "verify") {
          for (const f of fams) {
            const ids = sel.filter((n) => FAMILY[n.board] === f).map((n) => n.id);
            await runAction("verify", ids, { firmware_id: +fd.get(`fw_${f}`) });
          }
          return;
        }
        const assignments = {};
        for (const n of sel) assignments[n.id] = +fd.get(`fw_${FAMILY[n.board]}`);
        const r = await api("POST", "/api/deployments", { assignments, verify: fd.has("verify"), reset: fd.has("reset"), erase_all: fd.has("erase_all") });
        S.deployments.add(r.id);
        toast(`Deployment #${r.id} started on ${r.nodes} node(s). Progress shows on the wall.`, "info");
      });
      return;
    }
    if (action === "serial_write") {
      dialog("Send a line to the node UART", `<label>Text (a newline is added)<input name="line" required maxlength="512" placeholder="rpl-set-root 1"></label>
        <p class="muted small">Contiki-NG nodes built with the shell module accept commands such as <code>help</code>, <code>rpl-set-root 1</code>, <code>tsch-status</code>, <code>reboot</code>.</p>`,
      "Send", async (fd) => { await runAction("serial_write", nodes, { line: fd.get("line") }); });
      return;
    }
    if (action === "logs") { S.logNodes = new Set(nodes); go("/logs"); return; }
    if (action === "reserve") { reserveDialog(nodes); return; }
    if (["erase", "power_off"].includes(action)) {
      dialog(`${ACTION_LABEL[action]} ${nodes.length} node(s)?`, `<p>${action === "erase" ? "The flash of" : "USB power to"} node(s) ${ranges(nodes)} will be ${action === "erase" ? "erased" : "switched off"}.</p>`,
        ACTION_LABEL[action], async () => { await runAction(action, nodes); });
      return;
    }
    await runAction(action, nodes);
  }
  function reserveDialog(nodes) {
    const now = Date.now() / 1000;
    dialog("Reserve nodes", `<label>Nodes<input name="nodes" value="${esc(ranges(nodes || []))}" required></label>
      <div class="row"><label>Start<input type="datetime-local" name="start" value="${localInput(now)}"></label>
      <label>Duration (minutes)<input type="number" name="minutes" value="120" min="5" required></label></div>
      <label>Purpose<input name="purpose" maxlength="200" placeholder="e.g. Orchestra vs minimal schedule, 6 runs"></label>`,
    "Reserve", async (fd) => {
      const r = await api("POST", "/api/reservations", {
        nodes: parseNodes(fd.get("nodes")), start: new Date(fd.get("start")).getTime() / 1000,
        duration_minutes: +fd.get("minutes"), purpose: fd.get("purpose"),
      });
      toast(`Reservation #${r.id}: nodes ${ranges(r.nodes)} until ${fmtDate(r.end_ts)}`);
      softRefresh();
    });
  }

  // ------------------------------------------------------------------ nodes page
  async function pgNodes(main) {
    await Promise.all([loadNodes(), loadGateways()]);
    const rows = [...S.nodes.values()];
    main.innerHTML = `<div class="page-head"><h1>Nodes</h1><span class="muted">${rows.length} nodes</span><span class="grow"></span>
        <a class="btn" href="/api/nodes/deployment.c" download="tb-deployment.c">Download Contiki-NG deployment file</a></div>
      <div class="section table-wrap"><table><thead><tr><th></th><th class="num">Node</th><th>Gateway / port</th><th>Board</th><th>Probe</th><th>EUI-64</th>
        <th>State</th><th>Firmware</th><th>Reserved by</th><th>Position (x, y, z)</th>${isAdmin() ? "<th></th>" : ""}</tr></thead><tbody>
        ${rows.map((n) => {
          const [st, label] = nodeState(n);
          return `<tr><td><input type="checkbox" data-act="rowsel" data-node="${n.id}" ${S.sel.has(n.id) ? "checked" : ""} aria-label="Select node ${n.id}"></td>
          <td class="num"><b>${n.id}</b></td><td>${esc(n.gateway_id)} / ${n.hub_port ?? "?"}</td><td>${esc(n.board_name)}</td>
          <td class="mono">${esc(n.probe_serial)}</td><td class="mono">${esc(n.eui64 || "–")}</td>
          <td><span class="pill ${st === "running" ? "ok" : st === "error" ? "error" : st === "busy" ? "scheduled" : "cancelled"}">${esc(label)}</span>${n.enabled ? "" : ' <span class="pill error">maintenance</span>'}</td>
          <td>${esc(n.fw_name || "–")}${n.fw_flashed_at ? `<br><span class="muted small">${fmtDate(n.fw_flashed_at)}</span>` : ""}</td>
          <td>${esc(n.reserved_by || "")}</td><td>${[n.x, n.y, n.z].map((v) => v ?? "–").join(", ")}</td>
          ${isAdmin() ? `<td><button data-act="editnode" data-node="${n.id}">Edit</button></td>` : ""}</tr>`;
        }).join("")}</tbody></table></div>
      <p class="muted small">The deployment file maps testbed node IDs to EUI-64 addresses for the Contiki-NG deployment module, so <code>node_id</code> in your firmware equals the node number shown here. Read EUI-64s first (select nodes → EUI-64).</p>`;
  }
  function editNode(id) {
    const n = S.nodes.get(id);
    dialog(`Edit node ${id}`, `<label>Label<input name="label" value="${esc(n.label)}"></label>
      <div class="row"><label>x (m)<input name="x" type="number" step="any" value="${n.x ?? ""}"></label><label>y (m)<input name="y" type="number" step="any" value="${n.y ?? ""}"></label>
      <label>z (m)<input name="z" type="number" step="any" value="${n.z ?? ""}"></label></div>
      <label>Board<select name="board">${Object.keys(FAMILY).map((b) => `<option ${b === n.board ? "selected" : ""}>${b}</option>`).join("")}</select></label>
      <label>Notes<textarea name="notes" rows="2">${esc(n.notes)}</textarea></label>
      <label class="check"><input type="checkbox" name="enabled" ${n.enabled ? "checked" : ""}> Available to researchers (uncheck for maintenance)</label>
      <p class="muted small">Probe ${esc(n.probe_serial)} on ${esc(n.gateway_id)}. To move a board, re-plug it: the testbed follows its probe serial.</p>
      <button type="button" class="danger" data-act="delnode" data-node="${id}">Remove node from inventory</button>`,
    "Save", async (fd) => {
      const num = (k) => (fd.get(k) === "" ? null : +fd.get(k));
      await api("PATCH", `/api/nodes/${id}`, { label: fd.get("label"), x: num("x"), y: num("y"), z: num("z"), board: fd.get("board"), notes: fd.get("notes"), enabled: fd.has("enabled") });
      toast(`Node ${id} saved`);
      route();
    });
  }

  // ------------------------------------------------------------------ firmware page
  async function pgFirmware(main) {
    await loadFirmware();
    main.innerHTML = `<div class="page-head"><h1>Firmware</h1><span class="muted">${S.firmware.length} image(s) visible to you</span></div>
      <div class="section"><h2>Upload a compiled image</h2>
        <form id="fw-form"><div class="drop" id="drop">Drop an ELF, Intel HEX or BIN file here, or <label style="display:inline;color:var(--blue);cursor:pointer">choose a file<input type="file" name="file" id="fw-file" hidden></label>.
          <div id="fw-chosen" class="small"></div></div>
          <div class="row" style="margin-top:12px"><label>Name<input name="name" placeholder="e.g. orchestra-node-v3"></label>
          <label>Description<input name="description" placeholder="Contiki-NG commit, configuration, purpose"></label></div>
          <label class="check"><input type="checkbox" name="public"> Visible to all researchers</label>
          <div class="actions"><button type="submit" class="primary">Upload</button><button type="button" data-act="fw-inspect">Check without uploading</button></div>
        </form><div id="fw-report"></div>
        <p class="muted small">Every image is checked before it is stored: the chip family is read from the CCFG block at the end of flash, and images that would disable JTAG or would not boot are refused.</p></div>
      <div class="section table-wrap"><table><thead><tr><th>#</th><th>Name</th><th>Fits</th><th>Format</th><th class="num">Size</th><th>SHA-256</th><th>Owner</th><th>Uploaded</th><th></th></tr></thead><tbody>
      ${S.firmware.map((f) => `<tr><td>${f.id}</td><td><b>${esc(f.name)}</b>${f.public ? ' <span class="pill ok">public</span>' : ""}<br><span class="muted small">${esc(f.description)}</span>
        ${f.warnings.length ? `<br><span class="small" style="color:var(--amber)">${esc(f.warnings.join(" "))}</span>` : ""}</td>
        <td>${f.boards.map(esc).join("<br>")}</td><td>${f.format}</td><td class="num">${fmtBytes(f.size)}</td><td class="mono" title="${f.sha256}">${f.sha256.slice(0, 12)}…</td>
        <td>${esc(f.owner)}</td><td>${fmtDate(f.created_at)}</td>
        <td><button data-act="fw-detail" data-id="${f.id}">Details</button> <a class="btn" href="/api/firmware/${f.id}/download">Download</a>
        ${f.owner_id === S.me.id || isAdmin() ? `<button class="danger" data-act="fw-del" data-id="${f.id}">Delete</button>` : ""}</td></tr>`).join("") ||
        `<tr><td colspan="9" class="muted">No firmware yet. Build one with firmware/build.sh and upload it above.</td></tr>`}</tbody></table></div>`;
    const drop = $("#drop"), input = $("#fw-file");
    const show = () => { $("#fw-chosen").textContent = input.files[0] ? `Selected: ${input.files[0].name} (${fmtBytes(input.files[0].size)})` : ""; };
    input.onchange = show;
    drop.ondragover = (e) => { e.preventDefault(); drop.classList.add("over"); };
    drop.ondragleave = () => drop.classList.remove("over");
    drop.ondrop = (e) => { e.preventDefault(); drop.classList.remove("over"); input.files = e.dataTransfer.files; show(); };
    $("#fw-form").onsubmit = async (e) => {
      e.preventDefault();
      const fd = new FormData(e.target);
      if (!input.files[0]) { toast("Choose a firmware file first.", "err"); return; }
      fd.set("public", fd.has("public") ? "true" : "false");
      try {
        const f = await api("POST", "/api/firmware", fd);
        toast(`Firmware #${f.id} ${f.name} stored (${f.family}).`);
        route();
      } catch (err) { $("#fw-report").innerHTML = `<p style="color:var(--red)">${esc(err.message)}</p>`; }
    };
  }
  function reportHTML(r) {
    const c = r.ccfg || {};
    return `<dl class="kv"><dt>Format</dt><dd>${esc(r.format)}</dd><dt>Chip family</dt><dd>${esc(r.family || "unknown")} ${esc(r.layout || "")}</dd>
      <dt>Flash used</dt><dd>${r.flash_bytes ? fmtBytes(r.flash_bytes) : "–"} (${esc(r.lowest)}–${esc(r.highest)})</dd>
      <dt>SHA-256</dt><dd class="mono">${esc(r.sha256)}</dd>
      <dt>JTAG (CPU DAP)</dt><dd>${c.cpu_dap_enabled ? "enabled" : `<b style="color:var(--red)">disabled (${esc(c.cpu_dap_enable_value)})</b>`}</dd>
      <dt>ROM bootloader</dt><dd>${c.rom_bootloader_enabled ? `enabled, backdoor ${c.bootloader_backdoor_enabled ? `on DIO${c.bootloader_backdoor_pin} (active ${c.bootloader_backdoor_level ? "high" : "low"})` : "off"}` : "disabled"}</dd>
      <dt>Image valid</dt><dd>${esc(c.image_valid_conf)}</dd>
      <dt>Vector table</dt><dd>${r.vector_table ? `SP ${esc(r.vector_table.initial_sp)}, reset ${esc(r.vector_table.reset_handler)}` : "–"}</dd></dl>
      ${(r.errors || []).map((e) => `<p style="color:var(--red)">${esc(e)}</p>`).join("")}${(r.warnings || []).map((e) => `<p style="color:var(--amber)">${esc(e)}</p>`).join("")}`;
  }

  // ------------------------------------------------------------------ logs page
  const hue = (n) => (n * 47) % 360;
  async function pgLogs(main) {
    await loadNodes();
    const usable = [...S.nodes.values()].filter(canUse);
    for (const id of [...S.logNodes]) if (!usable.find((n) => n.id === id)) S.logNodes.delete(id);
    main.innerHTML = `<div class="page-head"><h1>Live logs</h1><span class="grow"></span>
        <input id="log-filter" placeholder="Filter: text or /regex/" style="width:240px" value="${esc(S.logFilterText || "")}">
        <button data-act="log-pause">${S.logPaused ? "Resume" : "Pause"}</button><button data-act="log-clear">Clear</button>
        <button data-act="log-recent">Load recent lines</button></div>
      <div class="section" style="padding:10px 14px">
        ${usable.length ? `<div class="chips">${usable.map((n) => `<button class="chip ${S.logNodes.has(n.id) ? "on" : ""}" data-act="log-chip" data-node="${n.id}">${n.id}</button>`).join("")}
          <button class="link small" data-act="log-all">all</button> <button class="link small" data-act="log-none">none</button></div>`
          : `<p class="muted">You can watch the serial output of nodes you have reserved. Reserve nodes first.</p>`}
      </div>
      <div class="console" id="console" role="log" aria-live="off"></div>
      <form class="actions" id="send-form" style="margin-top:10px"><input name="line" placeholder="Send a line to the selected nodes (e.g. help)" style="flex:1" maxlength="512">
        <button>Send</button></form>`;
    S.logCount = 0;
    subscribeLogs();
    $("#log-filter").oninput = (e) => {
      const v = e.target.value.trim();
      S.logFilterText = v;
      try { S.logFilter = v ? (v.startsWith("/") && v.endsWith("/") && v.length > 2 ? new RegExp(v.slice(1, -1)) : v) : null; } catch (_) { S.logFilter = null; }
    };
    $("#send-form").onsubmit = async (e) => {
      e.preventDefault();
      const line = new FormData(e.target).get("line");
      if (!S.logNodes.size) { toast("Select at least one node above.", "err"); return; }
      await runAction("serial_write", [...S.logNodes], { line });
      e.target.reset();
    };
  }
  function matches(text) {
    const f = S.logFilter;
    if (!f) return true;
    return typeof f === "string" ? text.includes(f) : f.test(text);
  }
  function appendLog(node, lines) {
    if (S.logPaused || !S.logNodes.has(node)) return;
    const con = $("#console");
    if (!con) return;
    const stick = con.scrollTop + con.clientHeight >= con.scrollHeight - 30;
    const frag = document.createDocumentFragment();
    for (const [ts, text] of lines) {
      if (!matches(text)) continue;
      const d = document.createElement("div");
      d.className = "ln" + (text.startsWith("TB:") ? " tb" : /\[WARN/.test(text) ? " warn" : /\[ERR/.test(text) ? " err" : "");
      const t = document.createElement("span"); t.className = "t"; t.textContent = fmtTime(ts, true) + " ";
      const n = document.createElement("span"); n.className = "n"; n.textContent = node; n.style.color = `hsl(${hue(node)} 70% 68%)`;
      d.append(t, n, document.createTextNode(text));
      frag.appendChild(d);
      S.logCount++;
    }
    con.appendChild(frag);
    while (con.childElementCount > 4000) con.firstElementChild.remove();
    if (stick) con.scrollTop = con.scrollHeight;
  }
  async function loadRecent() {
    const con = $("#console");
    if (!con) return;
    const all = [];
    for (const id of S.logNodes) {
      try { for (const [ts, text] of await api("GET", `/api/nodes/${id}/logs?n=200`)) all.push([ts, id, text]); } catch (e) { toast(e.message, "err"); }
    }
    all.sort((a, b) => a[0] - b[0]);
    con.innerHTML = "";
    const paused = S.logPaused; S.logPaused = false;
    for (const [ts, id, text] of all) appendLog(id, [[ts, text]]);
    S.logPaused = paused;
  }

  // ------------------------------------------------------------------ reservations page
  async function pgReservations(main) {
    await loadNodes();
    const res = await api("GET", "/api/reservations?include_past=true");
    const now = Date.now() / 1000, t0 = now - 2 * 3600, span = 48 * 3600;
    const bar = (r) => {
      const a = Math.max(0, (r.start_ts - t0) / span), b = Math.min(1, (r.end_ts - t0) / span);
      return `<div class="tl" title="${fmtDate(r.start_ts)} → ${fmtDate(r.end_ts)}">${b > 0 && a < 1 ? `<i class="${r.user_id === S.me.id ? "mine" : ""}" style="left:${a * 100}%;width:${Math.max(0.5, (b - a) * 100)}%"></i>` : ""}<span class="now" style="left:${(2 / 48) * 100}%"></span></div>`;
    };
    main.innerHTML = `<div class="page-head"><h1>Reservations</h1><span class="grow"></span><button class="primary" data-act="res-new">Reserve nodes…</button></div>
      <div class="section"><h2>Check availability</h2><form class="row" id="avail-form">
        <label>From<input type="datetime-local" name="start" value="${localInput(now)}"></label>
        <label>Duration (minutes)<input type="number" name="minutes" value="120" min="5"></label>
        <div><button>Check</button></div></form><div id="avail-out" class="small"></div></div>
      <div class="section table-wrap"><h2>Bookings <span class="muted small">(bar: 2 h ago to 46 h ahead; red line = now; green = yours)</span></h2>
      <table><thead><tr><th>#</th><th>User</th><th>Nodes</th><th>From</th><th>To</th><th>Next 48 h</th><th>Status</th><th>Purpose</th><th></th></tr></thead><tbody>
      ${res.slice().reverse().map((r) => `<tr><td>${r.id}</td><td>${esc(r.username)}</td><td>${ranges(r.nodes)}</td><td>${fmtDate(r.start_ts)}</td><td>${fmtDate(r.end_ts)}</td>
        <td>${bar(r)}</td><td><span class="pill ${r.status}">${r.status}</span>${r.experiment_id ? ` <a href="/experiment/${r.experiment_id}">exp #${r.experiment_id}</a>` : ""}</td><td>${esc(r.purpose)}</td>
        <td>${(r.user_id === S.me.id || isAdmin()) ? `${r.status === "active" && !r.experiment_id ? `<button data-act="res-end" data-id="${r.id}">${r.start_ts <= now ? "Release" : "Cancel"}</button>` : ""}
          <a class="btn" href="/api/reservations/${r.id}/logs.zip">Logs</a>` : ""}</td></tr>`).join("") || `<tr><td colspan="9" class="muted">No reservations in the last week or ahead.</td></tr>`}
      </tbody></table></div>`;
    $("#avail-form").onsubmit = async (e) => {
      e.preventDefault();
      const fd = new FormData(e.target);
      const s = new Date(fd.get("start")).getTime() / 1000;
      const r = await api("GET", `/api/availability?start=${s}&end=${s + +fd.get("minutes") * 60}`);
      $("#avail-out").innerHTML = `<p><b>Free:</b> ${ranges(r.free) || "none"}<br><b>Booked:</b> ${ranges(r.busy) || "none"}</p>`;
    };
  }

  // ------------------------------------------------------------------ experiments
  async function pgExperiments(main) {
    const rows = await api("GET", "/api/experiments");
    main.innerHTML = `<div class="page-head"><h1>Experiments</h1><span class="grow"></span><a class="btn primary" href="/experiments/new">New experiment</a></div>
      <div class="section table-wrap"><table><thead><tr><th>#</th><th>Name</th><th>Status</th><th>Owner</th><th>Start</th><th class="num">Nodes</th><th class="num">Duration</th><th>Repeat of</th></tr></thead><tbody>
      ${rows.map((e) => `<tr><td>${e.id}</td><td><a href="/experiment/${e.id}">${esc(e.name)}</a></td><td><span class="pill ${e.status}">${e.status}</span></td>
        <td>${esc(e.username)}</td><td>${fmtDate(e.scheduled_start)}</td><td class="num">${e.spec.nodes.length}</td><td class="num">${fmtDur(e.spec.duration)}</td>
        <td>${e.parent_id ? `<a href="/experiment/${e.parent_id}">#${e.parent_id}</a>` : ""}</td></tr>`).join("") ||
        `<tr><td colspan="8" class="muted">No experiments yet. An experiment flashes its nodes, starts them together, runs a timeline of actions and archives everything for your paper.</td></tr>`}</tbody></table></div>`;
  }

  const TL_ACTIONS = ["serial_write", "reset", "power_off", "power_on", "power_cycle", "halt", "resume", "reset_hold", "reset_release", "flash", "erase", "random_failures", "mark"];
  function tlRow(ev = {}) {
    const args = ev.args && Object.keys(ev.args).length ? JSON.stringify(ev.args) : ev.action === "serial_write" ? '{"line": "rpl-set-root 1"}' : "";
    return `<tr><td><input name="at" type="number" step="any" min="0" value="${ev.at ?? 0}" style="width:80px"></td>
      <td><select name="action">${TL_ACTIONS.map((a) => `<option ${a === ev.action ? "selected" : ""}>${a}</option>`).join("")}</select></td>
      <td><input name="nodes" value="${esc(ev.nodes ? (ev.nodes === "all" ? "all" : ranges(ev.nodes)) : "")}" placeholder="all"></td>
      <td><input name="args" value="${esc(args)}" class="mono" placeholder='{"line": "…"}'></td>
      <td><button type="button" class="link" data-act="tl-del">remove</button></td></tr>`;
  }
  async function pgNewExperiment(main, base) {
    await Promise.all([loadNodes(), loadFirmware()]);
    const sel = S.sel.size ? [...S.sel] : [...S.nodes.values()].filter((n) => n.mine).map((n) => n.id);
    const spec = base || {
      name: "", description: "", nodes: sel, duration: 1800, options: { verify: true, start_mode: "reset", stop_action: "none", require_all: true },
      timeline: [{ at: 10, action: "serial_write", nodes: sel.slice(0, 1), args: { line: "rpl-set-root 1" } }],
    };
    const o = spec.options || {};
    main.innerHTML = `<div class="page-head"><h1>New experiment</h1></div>
      <form id="exp-form">
      <div class="section"><h2>What and where</h2>
        <div class="row"><label>Name<input name="name" required value="${esc(spec.name)}" placeholder="e.g. Orchestra, 39 senders, 30 s interval"></label>
        <label>Nodes<input name="nodes" required value="${esc(ranges(spec.nodes || []))}"></label></div>
        <label>Description<textarea name="description" rows="2" style="font-family:var(--body)">${esc(spec.description)}</textarea></label>
        <div class="row"><label>Duration (seconds, after the synchronised start)<input name="duration" type="number" min="10" value="${spec.duration}"></label>
        <label>Start (empty = as soon as possible)<input name="start" type="datetime-local" value="${spec.start ? localInput(spec.start) : ""}"></label></div>
        <p class="muted small">If you already hold a reservation that covers these nodes for start + 5 min + duration, the experiment runs inside it; otherwise it books the nodes itself.</p></div>
      <div class="section"><h2>Firmware</h2>
        <div class="row"><label>CC2650 nodes<select name="fw_cc26x0"><option value="">Keep the current firmware</option>${fwOptions("cc26x0")}</select></label>
        <label>CC2652 nodes<select name="fw_cc26x2"><option value="">Keep the current firmware</option>${fwOptions("cc26x2")}</select></label></div>
        <label>Per-node overrides (one per line: node=firmware number, e.g. a root image)<textarea name="overrides" rows="2" placeholder="1=12"></textarea></label>
        <div class="row"><label class="check"><input type="checkbox" name="verify" ${o.verify !== false ? "checked" : ""}> Verify after flashing</label>
        <label class="check"><input type="checkbox" name="erase_all" ${o.erase_all ? "checked" : ""}> Erase whole flash first</label>
        <label class="check"><input type="checkbox" name="require_all" ${o.require_all !== false ? "checked" : ""}> Abort if any node fails to flash</label></div>
        <div class="row"><label>Synchronised start<select name="start_mode">${["reset", "power_cycle", "none"].map((m) => `<option ${m === o.start_mode ? "selected" : ""}>${m}</option>`).join("")}</select></label>
        <label>At the end<select name="stop_action">${["none", "erase", "power_off", "halt", "reset_hold"].map((m) => `<option ${m === o.stop_action ? "selected" : ""}>${m}</option>`).join("")}</select></label></div></div>
      <div class="section"><h2>Timeline</h2><p class="muted small">Times are seconds after the synchronised start (t0). Arguments are JSON:
        serial_write <code>{"line": "rpl-set-root 1"}</code> · flash <code>{"firmware_id": 7}</code> ·
        random_failures <code>{"count": 3, "mode": "power", "duration": 120, "seed": 42, "window": [300, 600], "exclude": [1]}</code> (modes: power, halt, reset_hold, reset; window end + duration must not exceed the experiment duration) · mark <code>{"label": "phase 2"}</code>.</p>
        <table class="tl-table"><thead><tr><th>At (s)</th><th>Action</th><th>Nodes</th><th>Arguments</th><th></th></tr></thead><tbody id="tl-body">${(spec.timeline || []).map(tlRow).join("")}</tbody></table>
        <div class="actions"><button type="button" data-act="tl-add">Add step</button>
        <button type="button" data-act="tl-tpl" data-tpl="failure">Add power failure + recovery</button>
        <button type="button" data-act="tl-tpl" data-tpl="random">Add random failures</button></div></div>
      <div class="section"><h2>Review and submit</h2>
        <div class="actions"><button type="button" data-act="exp-preview">Show JSON</button><button type="button" data-act="exp-loadjson">Load JSON…</button>
        <span class="grow"></span><button class="primary">Submit experiment</button></div>
        <textarea id="exp-json" rows="12" hidden></textarea></div></form>`;
    if (base) {  // loaded or repeated specification: keep it verbatim unless edited in the form
      const fw = base.firmware || {};
      const map = fw.per_node || (fw.default === undefined ? fw : null);
      if (map) $("[name=overrides]").value = Object.entries(map).map(([n, f]) => `${n}=${f}`).join("\n");
      const box = $("#exp-json");
      box.value = JSON.stringify(base, null, 2); box.hidden = false; box.dataset.edited = "1";
      box.oninput = () => (box.dataset.edited = "1");
      toast("Specification loaded. Submit sends the JSON shown at the bottom; use Show JSON to rebuild it from the form.", "info", 9000);
    }
    $("#exp-form").onsubmit = async (e) => {
      e.preventDefault();
      try {
        const s = buildSpec();
        const r = await api("POST", "/api/experiments", s);
        toast(`Experiment #${r.id} scheduled for ${fmtDate(r.scheduled_start)}.`);
        go(`/experiment/${r.id}`);
      } catch (err) { toast(err.message, "err", 12000); }
    };
  }
  function buildSpec() {
    const jsonBox = $("#exp-json");
    if (!jsonBox.hidden && jsonBox.dataset.edited === "1") return JSON.parse(jsonBox.value);
    const f = new FormData($("#exp-form"));
    const nodes = parseNodes(f.get("nodes"));
    const perNode = {};
    for (const n of nodes) {
      const node = S.nodes.get(n);
      if (!node) throw new Error(`unknown node ${n}`);
      const fw = f.get(`fw_${FAMILY[node.board]}`);
      if (fw) perNode[n] = +fw;
    }
    for (const line of String(f.get("overrides")).split("\n")) {
      const m = line.trim().match(/^(\d+)\s*=\s*(\d+)$/);
      if (m) perNode[+m[1]] = +m[2]; else if (line.trim()) throw new Error(`override "${line}" must look like node=firmware`);
    }
    const anyFw = Object.keys(perNode).length;
    if (anyFw && anyFw !== nodes.length) throw new Error("choose firmware for every board type in the experiment, or keep the current firmware for all");
    const timeline = $$("#tl-body tr").map((tr, i) => {
      const g = (n) => $(`[name=${n}]`, tr).value.trim();
      const ev = { at: +g("at"), action: g("action") };
      if (g("nodes") && g("nodes") !== "all") ev.nodes = parseNodes(g("nodes"));
      if (g("args")) { try { ev.args = JSON.parse(g("args")); } catch (_) { throw new Error(`timeline step ${i + 1}: arguments are not valid JSON`); } }
      return ev;
    });
    const start = f.get("start") ? new Date(f.get("start")).getTime() / 1000 : null;
    return {
      name: f.get("name"), description: f.get("description"), nodes, duration: +f.get("duration"), start,
      firmware: anyFw ? { per_node: perNode } : null,
      options: { verify: f.has("verify"), erase_all: f.has("erase_all"), require_all: f.has("require_all"), start_mode: f.get("start_mode"), stop_action: f.get("stop_action") },
      timeline,
    };
  }

  async function pgExperiment(main, id) {
    const e = await api("GET", `/api/experiments/${id}`);
    const events = await api("GET", `/api/experiments/${id}/events`);
    const active = ["scheduled", "preparing", "running", "stopping"].includes(e.status);
    const results = {};
    for (const ev of events) if (ev.kind === "result") (results[ev.index] = results[ev.index] || []).push(ev);
    const executed = Object.fromEntries(events.filter((x) => x.kind === "timeline").map((x) => [x.index, x]));
    const count = (k) => { const l = events.filter((x) => x.kind === k); return l.length ? `${l.filter((x) => x.ok).length}/${l.length} ok` : "–"; };
    const fwIds = [...new Set(Object.values(e.spec.firmware || {}))];
    main.innerHTML = `<div class="page-head"><h1>#${e.id} ${esc(e.name)}</h1><span class="pill ${e.status}">${e.status}</span><span class="grow"></span>
        ${active ? `<button class="danger" data-act="exp-cancel" data-id="${id}">${e.status === "scheduled" ? "Cancel" : "Stop now"}</button>` : `<a class="btn primary" href="/api/experiments/${id}/bundle.zip">Download data bundle</a>`}
        <button data-act="exp-clone" data-id="${id}">Repeat…</button></div>
      ${e.error ? `<div class="section" style="border-color:var(--red)"><b>Error:</b> ${esc(e.error)}</div>` : ""}
      <div class="cols"><div class="section"><h2>Run</h2><dl class="kv">
        <dt>Owner</dt><dd>${esc(e.username)}</dd><dt>Scheduled</dt><dd>${fmtDate(e.scheduled_start)}</dd>
        <dt>Started</dt><dd>${fmtDate(e.started_at)}</dd><dt>t0 (synchronised start)</dt><dd>${fmtDateS(e.t0)}</dd>
        <dt>Ended</dt><dd>${fmtDate(e.ended_at)}</dd><dt>Duration</dt><dd>${fmtDur(e.spec.duration)}</dd>
        <dt>Nodes</dt><dd>${ranges(e.spec.nodes)}</dd><dt>Firmware</dt><dd>${fwIds.length ? fwIds.map((f) => `#${f}`).join(", ") : "kept as flashed"}</dd>
        <dt>Flash / start / stop</dt><dd>${count("flash")} / ${count("start")} / ${count("stop")}</dd>
        ${e.parent_id ? `<dt>Repeat of</dt><dd><a href="/experiment/${e.parent_id}">#${e.parent_id}</a></dd>` : ""}</dl>
        ${e.description ? `<p style="margin-top:10px">${esc(e.description)}</p>` : ""}</div>
      <div class="section"><h2>Serial lines captured</h2><div class="table-wrap"><table><tr><th>Node</th><th class="num">Lines</th><th></th></tr>
        ${e.spec.nodes.map((n) => `<tr><td>${n}</td><td class="num">${e.log_lines[n] || 0}</td><td>${e.log_lines[n] ? `<a href="/api/experiments/${id}/logs/${n}" target="_blank" rel="noopener">view</a>` : ""}</td></tr>`).join("")}</table></div></div></div>
      <div class="section table-wrap"><h2>Timeline</h2><table><thead><tr><th>Planned (s)</th><th>Executed (s)</th><th>Action</th><th>Nodes</th><th>Arguments</th><th>Result</th></tr></thead><tbody>
      ${e.spec.timeline.map((t) => { const r = results[t.index] || []; const x = executed[t.index];
        return `<tr><td class="num">${t.at}</td><td class="num">${x && x.t_rel != null ? x.t_rel.toFixed(2) : "–"}</td><td>${esc(t.action)}${t.origin ? ` <span class="muted small">(${esc(t.origin)}, seed ${esc(t.seed)})</span>` : ""}</td>
        <td>${t.nodes ? ranges(t.nodes) : ""}</td><td class="mono">${esc(Object.keys(t.args || {}).length ? JSON.stringify(t.args) : "")}</td>
        <td>${r.length ? r.map((y) => `<span class="pill ${y.ok ? "ok" : "error"}" title="${esc(y.error || "")}">${y.node}${y.ok ? "" : " failed"}</span>`).join(" ") : x ? "done" : ""}</td></tr>`; }).join("") ||
        `<tr><td colspan="6" class="muted">No timeline steps: the nodes just run for the duration.</td></tr>`}</tbody></table></div>
      <p class="muted small">The data bundle holds the manifest (nodes, firmware hashes, tool versions, clock sync), every serial line with its timestamp, the event log and SHA-256 checksums. Analyse it with <code>analysis/analyze.py</code>.</p>`;
    if (active) S.timer = setInterval(() => { if (S.page === `experiment/${id}`) route(); }, 4000);
  }

  // ------------------------------------------------------------------ admin
  async function pgAdmin(main) {
    const [gws, probes, users, evs] = await Promise.all([api("GET", "/api/gateways"), api("GET", "/api/probes"), api("GET", "/api/users"), api("GET", "/api/events?limit=80")]);
    await loadNodes();
    const nextId = Math.max(0, ...S.nodes.keys()) + 1;
    main.innerHTML = `<div class="page-head"><h1>Administration</h1></div>
      <div class="section table-wrap"><h2>Gateways</h2><table><thead><tr><th>Gateway</th><th>Status</th><th>Agent</th><th>OpenOCD</th><th>uhubctl</th><th>Kernel</th><th class="num">Probes</th><th class="num">Nodes</th><th>Last seen</th><th></th></tr></thead><tbody>
      ${gws.map((g) => `<tr><td><b>${esc(g.id)}</b> <span class="muted small">${esc(g.location)}</span></td><td><span class="pill ${g.online ? "ok" : "error"}">${g.online ? "online" : "offline"}</span></td>
        <td>${esc(g.info.agent_version || "–")}</td><td>${esc(g.info.openocd || "–")}</td><td>${esc(g.info.uhubctl || "–")}</td><td class="small">${esc(g.info.kernel || "–")}</td>
        <td class="num">${g.probes}</td><td class="num">${g.nodes}</td><td>${fmtDate(g.last_seen)}</td><td><button data-act="gw-token" data-id="${esc(g.id)}">New token</button></td></tr>`).join("")}</tbody></table>
      <form class="row" id="gw-form" style="margin-top:12px"><label>Gateway ID<input name="id" required pattern="[a-z0-9][a-z0-9_-]{0,31}" placeholder="gw01"></label>
        <label>Name<input name="name" placeholder="Gateway01"></label><label>Location<input name="location" placeholder="Room 204, north wall"></label><div><button class="primary">Register gateway</button></div></form>
      <div id="gw-secret"></div></div>
      <div class="section table-wrap"><h2>Unassigned probes <span class="muted small">(LaunchPads seen by a gateway but not in the inventory)</span></h2>
      ${probes.unassigned.length ? `<table><thead><tr><th>Gateway</th><th>Probe serial</th><th>USB path</th><th>Hub port</th><th>Serial device</th><th>XDS110</th><th></th></tr></thead><tbody>
        ${probes.unassigned.map((p) => `<tr><td>${esc(p.gateway)}</td><td class="mono">${esc(p.serial)}</td><td class="mono">${esc(p.usb_path)}</td><td>${esc(p.hub_location)} / ${esc(p.hub_port)}</td>
        <td class="mono">${esc(p.tty)}</td><td class="small">${esc(p.product)}</td><td><button data-act="probe-assign" data-gw="${esc(p.gateway)}" data-serial="${esc(p.serial)}" data-next="${nextId}">Assign…</button></td></tr>`).join("")}</tbody></table>`
        : `<p class="muted">Every connected probe is assigned. Plug a LaunchPad into a gateway hub and it appears here within seconds.</p>`}</div>
      <div class="section table-wrap"><h2>Users</h2><table><thead><tr><th>User</th><th>Name</th><th>Role</th><th>Status</th><th></th></tr></thead><tbody>
      ${users.map((u) => `<tr><td><b>${esc(u.username)}</b></td><td>${esc(u.full_name)} <span class="muted small">${esc(u.email)}</span></td><td>${u.role}</td><td>${u.active ? "active" : "disabled"}</td>
        <td><button data-act="user-role" data-id="${u.id}" data-role="${u.role === "admin" ? "researcher" : "admin"}">Make ${u.role === "admin" ? "researcher" : "admin"}</button>
        <button data-act="user-active" data-id="${u.id}" data-active="${u.active ? 0 : 1}">${u.active ? "Disable" : "Enable"}</button>
        <button data-act="user-pw" data-id="${u.id}" data-name="${esc(u.username)}">Set password…</button>
        <button data-act="user-reset" data-id="${u.id}" data-name="${esc(u.username)}">Reset link</button>
        ${u.id === S.me.id ? "" : `<button class="danger" data-act="user-del" data-id="${u.id}" data-name="${esc(u.username)}">Remove</button>`}</td></tr>`).join("")}</tbody></table>
      <form class="row" id="user-form" style="margin-top:12px"><label>User name<input name="username" required pattern="[A-Za-z0-9_.\\-]{2,32}"></label><label>Full name<input name="full_name"></label>
        <label>E-mail<input name="email" type="email"></label><label>Initial password<input name="password" type="password" minlength="8" required></label>
        <label>Role<select name="role"><option>researcher</option><option>admin</option></select></label><div><button class="primary">Create user</button></div></form></div>
      <div class="section table-wrap"><h2>Audit log</h2><table>${evs.map((e) => `<tr><td class="small muted" style="white-space:nowrap">${fmtDateS(e.ts)}</td><td>${esc(e.kind)}</td><td>${esc(e.message)}</td></tr>`).join("")}</table></div>`;
    $("#gw-form").onsubmit = async (e) => {
      e.preventDefault();
      const fd = Object.fromEntries(new FormData(e.target));
      try {
        const r = await api("POST", "/api/gateways", fd);
        showSecret("#gw-secret", r.id, r.token);
        e.target.reset();
      } catch (err) { toast(err.message, "err"); }
    };
    $("#user-form").onsubmit = async (e) => {
      e.preventDefault();
      try { await api("POST", "/api/users", Object.fromEntries(new FormData(e.target))); toast("User created."); route(); } catch (err) { toast(err.message, "err"); }
    };
  }
  function showSecret(sel, gid, token) {
    $(sel).innerHTML = `<p style="margin-top:12px">Token for <b>${esc(gid)}</b>, shown once. Put it in <code>/etc/tischlab/gateway.ini</code> on that Raspberry Pi:</p>
      <div class="secret">[gateway]<br>id = ${esc(gid)}<br>token = ${esc(token)}</div>`;
  }

  // ------------------------------------------------------------------ account
  async function pgAccount(main) {
    const toks = await api("GET", "/api/tokens");
    main.innerHTML = `<div class="page-head"><h1>Account</h1><span class="muted">${esc(S.me.username)} · ${esc(S.me.role)}</span></div>
      <div class="cols"><div class="section"><h2>E-mail for password recovery</h2><form id="mail-form">
        <p class="muted small">Used only to send a password reset link.</p>
        <label>E-mail<input type="email" name="email" required value="${esc(S.me.email || "")}" autocomplete="email"></label>
        <label>Current password (to confirm)<input type="password" name="password" required autocomplete="current-password"></label>
        <button class="primary">Save e-mail</button></form>
        <h2 style="margin-top:22px">Change password</h2><form id="pw-form">
        <label>Current password<input type="password" name="old_password" required autocomplete="current-password"></label>
        <label>New password (at least 8 characters)<input type="password" name="new_password" minlength="8" required autocomplete="new-password"></label>
        <button class="primary">Change password</button></form></div>
      <div class="section"><h2>API tokens</h2><p class="muted small">For scripts and the <code>tbctl</code> command-line client. The REST API is documented at <a href="/api/docs" target="_blank" rel="noopener">/api/docs</a>.</p>
        <table>${toks.map((t) => `<tr><td><b>${esc(t.name)}</b></td><td class="small muted">created ${fmtDate(t.created_at)}, used ${fmtDate(t.last_used)}${t.expires_at ? `, expires ${fmtDate(t.expires_at)}` : ""}</td>
          <td><button class="danger" data-act="tok-del" data-id="${t.id}">Revoke</button></td></tr>`).join("") || `<tr><td class="muted">No tokens.</td></tr>`}</table>
        <form class="row" id="tok-form" style="margin-top:10px"><label>Token name<input name="name" required value="laptop"></label><label>Valid for (days, empty = no expiry)<input name="days" type="number" min="1"></label><div><button>Create token</button></div></form>
        <div id="tok-secret"></div></div></div>`;
    $("#mail-form").onsubmit = async (e) => {
      e.preventDefault();
      try { const r = await api("POST", "/api/auth/email", Object.fromEntries(new FormData(e.target))); S.me.email = r.email; toast("E-mail saved."); e.target.password.value = ""; } catch (err) { toast(err.message, "err"); }
    };
    $("#pw-form").onsubmit = async (e) => {
      e.preventDefault();
      try { await api("POST", "/api/auth/password", Object.fromEntries(new FormData(e.target))); toast("Password changed."); e.target.reset(); } catch (err) { toast(err.message, "err"); }
    };
    $("#tok-form").onsubmit = async (e) => {
      e.preventDefault();
      const fd = new FormData(e.target);
      const r = await api("POST", "/api/tokens", { name: fd.get("name"), days: fd.get("days") ? +fd.get("days") : null });
      $("#tok-secret").innerHTML = `<p style="margin-top:12px">Copy this token now; it is not shown again:</p><div class="secret">${esc(r.token)}</div>
        <p class="small muted">tbctl config --url ${esc(location.origin)} --token ${esc(r.token)}</p>`;
    };
  }

  // ------------------------------------------------------------------ event delegation
  document.addEventListener("click", async (e) => {
    const el = e.target.closest("[data-act]");
    if (!el) return;
    const act = el.dataset.act;
    const id = +el.dataset.id || +el.dataset.node || 0;
    try {
      switch (act) {
        case "cell": {
          const nid = +el.dataset.node;
          if (e.shiftKey && S.lastClick != null) {
            const [a, b] = [Math.min(S.lastClick, nid), Math.max(S.lastClick, nid)];
            for (let i = a; i <= b; i++) if (S.nodes.has(i)) S.sel.add(i);
          } else if (S.sel.has(nid)) S.sel.delete(nid); else S.sel.add(nid);
          S.lastClick = nid;
          for (const n of S.nodes.keys()) paintCell(n);
          paintSelbar();
          break;
        }
        case "gwsel": {
          const ids = [...S.nodes.values()].filter((n) => n.gateway_id === el.dataset.gw).map((n) => n.id);
          const all = ids.every((i) => S.sel.has(i));
          ids.forEach((i) => (all ? S.sel.delete(i) : S.sel.add(i)));
          for (const n of ids) paintCell(n);
          paintSelbar();
          break;
        }
        case "rowsel": if (el.checked) S.sel.add(id); else S.sel.delete(id); paintSelbar(); break;
        case "sel-mine": S.sel = new Set([...S.nodes.values()].filter((n) => n.mine).map((n) => n.id)); route(); break;
        case "sel-none": S.sel.clear(); for (const n of S.nodes.keys()) paintCell(n); $$("[data-act=rowsel]").forEach((c) => (c.checked = false)); paintSelbar(); break;
        case "nodeact": await nodeActionUI(el.dataset.action); break;
        case "more": S.more = !S.more; paintSelbar(); break;
        case "show-register": renderRegister(); break;
        case "show-login": renderLogin(); break;
        case "show-forgot": renderForgot(); break;
        case "release-res": await releaseUI(JSON.parse(el.dataset.nodes)); break;
        case "logout": await api("POST", "/api/auth/logout").catch(() => {}); S.me = null; renderLogin("Signed out."); break;
        case "editnode": editNode(id); break;
        case "delnode":
          if (confirm(`Remove node ${id} from the inventory? Its probe becomes unassigned.`)) { await api("DELETE", `/api/nodes/${id}`); $("#dlg").close(); toast(`Node ${id} removed.`); route(); }
          break;
        case "fw-inspect": {
          const f = $("#fw-file").files[0];
          if (!f) { toast("Choose a firmware file first.", "err"); break; }
          const fd = new FormData(); fd.set("file", f);
          $("#fw-report").innerHTML = reportHTML(await api("POST", "/api/firmware/inspect", fd));
          break;
        }
        case "fw-detail": {
          const f = await api("GET", `/api/firmware/${id}`);
          dialog(`Firmware #${f.id} ${f.name}`, reportHTML(f.meta.inspection || {}) +
            `<h3 style="margin-top:14px">Build metadata</h3><pre class="mono small" style="white-space:pre-wrap">${esc(JSON.stringify(Object.fromEntries(Object.entries(f.meta).filter(([k]) => k !== "inspection")), null, 2))}</pre>`, null, () => {});
          break;
        }
        case "fw-del":
          if (confirm("Delete this firmware? Experiments that used it keep their copy.")) { await api("DELETE", `/api/firmware/${id}`); toast("Firmware deleted."); route(); }
          break;
        case "log-chip": if (S.logNodes.has(id)) S.logNodes.delete(id); else S.logNodes.add(id); el.classList.toggle("on"); subscribeLogs(); break;
        case "log-all": S.logNodes = new Set([...S.nodes.values()].filter(canUse).map((n) => n.id)); subscribeLogs(); route(); break;
        case "log-none": S.logNodes.clear(); subscribeLogs(); route(); break;
        case "log-pause": S.logPaused = !S.logPaused; el.textContent = S.logPaused ? "Resume" : "Pause"; break;
        case "log-clear": $("#console").innerHTML = ""; break;
        case "log-recent": await loadRecent(); break;
        case "res-new": reserveDialog([...S.sel]); break;
        case "res-end": {
          const r = await api("DELETE", `/api/reservations/${id}`);
          toast(`Reservation #${id} ${r.status}.`); route(); break;
        }
        case "tl-add": $("#tl-body").insertAdjacentHTML("beforeend", tlRow({ at: 60, action: "reset" })); break;
        case "tl-del": el.closest("tr").remove(); break;
        case "tl-tpl": {
          const body = $("#tl-body");
          if (el.dataset.tpl === "failure") {
            body.insertAdjacentHTML("beforeend", tlRow({ at: 300, action: "power_off", nodes: [] }) + tlRow({ at: 420, action: "power_on", nodes: [] }));
            toast("Fill in the node(s) to fail in both rows.", "info");
          } else body.insertAdjacentHTML("beforeend", tlRow({ at: 300, action: "random_failures", args: { count: 3, mode: "power", duration: 120, seed: Math.floor(Math.random() * 1e6), window: [300, 600] } }));
          break;
        }
        case "exp-preview": {
          const box = $("#exp-json");
          box.value = JSON.stringify(buildSpec(), null, 2); box.hidden = false; box.dataset.edited = "0";
          box.oninput = () => (box.dataset.edited = "1");
          break;
        }
        case "exp-loadjson":
          dialog("Load a specification", `<label>Paste the JSON of an experiment (for example spec.json from a bundle)<textarea name="json" rows="14" required></textarea></label>`, "Load",
            async (fd) => { const spec = JSON.parse(fd.get("json")); await pgNewExperiment($("#main"), spec); });
          break;
        case "exp-cancel": { const r = await api("POST", `/api/experiments/${id}/cancel`); toast(`Experiment #${id}: ${r.status}.`); route(); break; }
        case "exp-clone":
          dialog(`Repeat experiment #${id}`, `<p>The new run uses the same nodes, firmware images and timeline (including the expanded random failures), so the results are directly comparable.</p>
            <label>Name<input name="name" placeholder="(default: same name + repeat note)"></label><label>Start (empty = as soon as possible)<input type="datetime-local" name="start"></label>`,
          "Schedule repeat", async (fd) => {
            const r = await api("POST", `/api/experiments/${id}/clone`, { name: fd.get("name") || null, start: fd.get("start") ? new Date(fd.get("start")).getTime() / 1000 : null });
            toast(`Experiment #${r.id} scheduled.`); go(`/experiment/${r.id}`);
          });
          break;
        case "gw-token": {
          const r = await api("POST", `/api/gateways/${el.dataset.id}/token`);
          showSecret("#gw-secret", r.id, r.token); toast(`New token for ${r.id}; the old one no longer works.`, "info"); break;
        }
        case "probe-assign":
          dialog(`Assign probe ${el.dataset.serial}`, `<div class="row"><label>Node ID<input name="id" type="number" min="1" value="${el.dataset.next}" required></label>
            <label>Board<select name="board">${Object.keys(FAMILY).map((b) => `<option>${b}</option>`).join("")}</select></label></div>
            <label>Label<input name="label" placeholder="e.g. desk 3, shelf B"></label>
            <div class="row"><label>x (m)<input name="x" type="number" step="any"></label><label>y (m)<input name="y" type="number" step="any"></label><label>z (m)<input name="z" type="number" step="any"></label></div>`,
          "Assign", async (fd) => {
            const num = (k) => (fd.get(k) === "" ? null : +fd.get(k));
            await api("POST", "/api/nodes", { id: +fd.get("id"), gateway_id: el.dataset.gw, probe_serial: el.dataset.serial, board: fd.get("board"), label: fd.get("label"), x: num("x"), y: num("y"), z: num("z") });
            toast(`Node ${fd.get("id")} created.`); route();
          });
          break;
        case "user-role": await api("PATCH", `/api/users/${id}`, { role: el.dataset.role }); route(); break;
        case "user-active": await api("PATCH", `/api/users/${id}`, { active: el.dataset.active === "1" }); route(); break;
        case "user-pw":
          dialog(`New password for ${el.dataset.name}`, `<label>Password (at least 8 characters)<input name="password" type="password" minlength="8" required></label>`, "Set password",
            async (fd) => { await api("PATCH", `/api/users/${id}`, { password: fd.get("password") }); toast("Password set; the user's sessions were signed out."); });
          break;
        case "user-reset": {
          const r = await api("POST", `/api/users/${id}/reset-link`);
          dialog(`Reset link for ${el.dataset.name}`, `<p>${r.emailed ? "The link was also e-mailed to the user." : "No e-mail was sent (mail is not set up or the user has no e-mail). Send this link to the user yourself."}</p>
            <div class="secret" style="word-break:break-all">${esc(r.link)}</div><p class="small muted">Valid for ${r.valid_minutes} minutes, works once.</p>`, null, () => {});
          break;
        }
        case "user-del":
          if (!confirm(`Remove user "${el.dataset.name}"?\n\nTheir active reservations are cancelled and their nodes freed. This cannot be undone.`)) break;
          { const r = await api("DELETE", `/api/users/${id}`); toast(`User ${el.dataset.name} ${r.result}.`); route(); }
          break;
        case "tok-del": await api("DELETE", `/api/tokens/${id}`); route(); break;
        default: break;
      }
    } catch (err) { toast(err.message, "err", 10000); }
  });
  document.addEventListener("submit", async (e) => {
    if (e.target.id === "register-form") {
      e.preventDefault();
      const f = new FormData(e.target);
      if (f.get("password") !== f.get("password2")) { $("#login-msg").textContent = "The two passwords differ."; return; }
      try {
        const r = await api("POST", "/api/auth/register", { username: f.get("username"), password: f.get("password"),
          full_name: f.get("full_name"), email: f.get("email"), code: f.get("code") || "" }, { quiet: true });
        S.me = r.user;
        start();
      } catch (err) { $("#login-msg").textContent = err.message; }
      return;
    }
    if (e.target.id === "forgot-form") {
      e.preventDefault();
      try { const r = await api("POST", "/api/auth/forgot", { identifier: new FormData(e.target).get("identifier") }, { quiet: true }); $("#login-msg").textContent = r.message; }
      catch (err) { $("#login-msg").textContent = err.message; }
      return;
    }
    if (e.target.id === "reset-form") {
      e.preventDefault();
      const f = new FormData(e.target);
      if (f.get("password") !== f.get("password2")) { $("#login-msg").textContent = "The two passwords differ."; return; }
      try {
        await api("POST", "/api/auth/reset", { token: new URLSearchParams(location.search).get("token") || "", password: f.get("password") }, { quiet: true });
        history.replaceState(null, "", "/"); renderLogin("Password changed. Please sign in.");
      } catch (err) { $("#login-msg").textContent = err.message; }
      return;
    }
    if (e.target.id !== "login-form") return;
    e.preventDefault();
    const fd = new FormData(e.target);
    try {
      const r = await api("POST", "/api/auth/login", { username: fd.get("username"), password: fd.get("password") }, { quiet: true });
      S.me = r.user;
      start();
    } catch (err) { $("#login-msg").textContent = err.message; }
  });
  const ctx = { S, api, toast, loadNodes, loadFirmware, nodeState, canUse, subscribeLogs };
  function go(path) { if (location.pathname !== path) history.pushState(null, "", path); return route(); }
  document.addEventListener("click", (e) => {
    const a = e.target.closest("a[href^='/']");
    if (!a || e.ctrlKey || e.metaKey || e.shiftKey || a.target || a.hasAttribute("download")) return;
    const u = a.getAttribute("href");
    if (u.startsWith("/api/") || u.startsWith("/static/") || u.startsWith("//")) return;
    e.preventDefault(); go(u);
  });
  window.addEventListener("popstate", route);

  async function start() {
    renderShell();
    connectWS();
    await loadNodes().catch(() => {}); await loadFirmware().catch(() => {});
    WL.init(ctx); WL.backfill().catch(() => {});
    await route();
    setInterval(() => { if (S.me && (S.page === "overview" || S.page === "nodes") && !$("#dlg").open) softRefresh(); }, 20000);
  }
  (async () => {
    if (location.pathname === "/reset") { renderReset(); return; }
    try { S.me = await api("GET", "/api/auth/me", undefined, { quiet: true }); start(); }
    catch (_) { renderLogin(); }
  })();
})();
