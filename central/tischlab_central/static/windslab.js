/* WiNDS Lab UI module: Deploy (upload + flash), incremental Topology with live metrics, 1 s Live logs.
 * Hooked into app.js through window.WLCtx. No external resources, no inline handlers (CSP safe). */
"use strict";
(() => {
  const SLOT_MS = 10;                       // TSCH timeslot length (Contiki-NG default 10 ms)
  const U32 = 4294967296;
  let C = null;                             // context from app.js
  const W = window.WL = {};
  const st = {
    topo: new Map(),                        // nodeId -> {role, addedAt}
    m: new Map(),                           // nodeId -> metrics
    logs: [], logSel: new Set(), paused: false, filter: "", dirty: false, stick: true,
    feed: [], pending: new Map(), fw: null, fwm: new Map(), seenFw: new Map(), mineSig: "", logKnown: new Set(), role: "node", sel: new Set(), pkts: [], timer: null, pick: null, topoDirty: true,
  };
  const KEY = () => `wl-topo-${C.S.me ? C.S.me.id : 0}`;
  const nid = (v) => (/^\d+$/.test(String(v)) ? +v : v);
  const cmp = (x, y) => String(x).localeCompare(String(y), undefined, { numeric: true });
  const fwOfId = (id) => (typeof id === "string" ? +id.slice(1) : fwidOf(id));
  const lab = (id) => (typeof id === "string" ? (+id.slice(1)).toString(16).toUpperCase().padStart(4, "0").slice(-4) : id);
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const $ = (s) => document.querySelector(s);

  // ------------------------------------------------------------ metrics engine
  function M(id) {
    if (!st.m.has(id)) st.m.set(id, { parent: null, parents: [], changes: 0, rank: null, tx: 0, txMax: -1, got: new Set(), lat: [], hops: null,
      rdc: null, prev: null, assoc: false, last: 0, booted: false, noroute: 0, rxRoot: 0 });
    return st.m.get(id);
  }
  const kv = (s) => { const o = {}; for (const m of s.matchAll(/(\w+)=(\S+)/g)) o[m[1]] = m[2]; return o; };
  const short = (n) => { const h = (n.eui64 || "").replace(/[^0-9a-f]/gi, "").toLowerCase(); return h.length >= 4 ? h.slice(-4) : null; };
  function idFromShort(s) {
    if (!s || s === "-") return null;
    for (const n of C.S.nodes.values()) if (short(n) === s) return n.id;
    const v = parseInt(s, 16);
    return C.S.nodes.has(v) ? v : (st.topo.has(v) ? v : null);
  }
  function addMember(id, role, via) {
    if (!st.topo.has(id)) { st.topo.set(id, { role: role || "node", at: Date.now(), v: via || "own" }); save(); st.topoDirty = true; st.feed.unshift(`${hhmmss()}  node ${lab(id)} added to topology${role === "root" ? " as Border Router" : via === "net" ? " (heard by the Border Router)" : ""}`); }
    else if (via !== "net" && st.topo.get(id).v === "net") { st.topo.get(id).v = "own"; save(); st.topoDirty = true; }
    else if (role === "root" && st.topo.get(id).role !== "root") { st.topo.get(id).role = "root"; save(); st.topoDirty = true; }
  }
  const root = () => [...st.topo].find(([, v]) => v.role === "root")?.[0] ?? null;
  function hhmmss() { return new Date().toTimeString().slice(0, 8); }
  function save() { try { localStorage.setItem(KEY(), JSON.stringify([...st.topo])); } catch (e) { /* ignore */ } }
  function load() { try { st.topo = new Map(JSON.parse(localStorage.getItem(KEY()) || "[]")); } catch (e) { st.topo = new Map(); } }

  function setParent(node, p) {   // shared by every source of parent information
    const m = M(node);
    if (p === m.parent || p == null) return;
    if (m.parent != null) { m.changes++; st.feed.unshift(`${hhmmss()}  node ${node} changed parent ${m.parent} → ${p}`); }
    else st.feed.unshift(`${hhmmss()}  node ${node} selected parent ${p}`);
    m.parent = p; m.parents.push(p); m.pAt = Date.now(); st.topoDirty = true;
  }
  // ---- firmware node id (16 bit, = last two bytes of the link-layer address) <-> testbed node number
  const fwidOf = (id) => { for (const [f, n] of st.fwm) if (n === id) return f; return null; };
  function learn(node, fw) {
    if (!fw) return; st.seenFw.set(fw, true);
    if (st.fwm.get(fw) === node) return;
    st.fwm.set(fw, node);
    const ghost = "f" + fw;                                   // a node first seen only through the Border Router: merge it
    if (st.m.has(ghost)) { const g = st.m.get(ghost); st.m.delete(ghost); const mine = M(node); for (const k of ["got", "lat", "d"]) if (g[k]) mine[k] = g[k]; mine.rdc = mine.rdc ?? g.rdc; mine.pLow = mine.pLow ?? g.pLow; mine.chRep = g.chRep; mine.chLocal = g.chLocal; mine.rxRoot = g.rxRoot; mine.last = Math.max(mine.last, g.last || 0); }
    if (st.topo.has(ghost)) { const t = st.topo.get(ghost); st.topo.delete(ghost); if (!st.topo.has(node)) st.topo.set(node, t); }
    for (const x of st.m.values()) if (x.parent === ghost) x.parent = node;
    save();
  }
  function nodeByLow(b) {                                      // parent / child are printed as the LOW BYTE of the firmware id
    if (!b) return null;
    for (const [f, n] of st.fwm) if ((f & 255) === b && (st.topo.has(n) || st.topo.size === 0)) return n;
    for (const id of st.topo.keys()) if (typeof id === "string" && (+id.slice(1) & 255) === b) return id;
    for (const [f, n] of st.fwm) if ((f & 255) === b) return n;
    for (const f of st.seenFw.keys()) if ((f & 255) === b) return st.fwm.get(f) ?? "f" + f;
    return null;
  }
  function tgt(fw, ts) {                                      // metrics record for a firmware id reported by the Border Router
    const id = st.fwm.get(fw) ?? "f" + fw; st.seenFw.set(fw, true);
    if (!st.topo.has(id)) addMember(id, "node", "net");
    const m = M(id); m.last = ts || Date.now() / 1000; return m;
  }
  function dda(node, ts, fw, ev, rest) {
    if (fw) learn(node, fw);
    const f = kv(rest.replace(/,/g, " ")), m = M(node); m.last = ts; m.dda = true;
    const isRoot = root() === node;
    if (ev === "ROOT") { addMember(node, "root"); m.isRoot = true; }
    else if (ev === "JOIN") m.joined = true;
    else if (ev === "PARENT" && !isRoot) {                    // newest line wins (src=tsch is the time source, src=rpl the routing parent)
      const p = +f.parent, old = +f.old, before = nodeByLow(m.pLow);
      const switched = f.old !== undefined && old && old !== p;
      if (switched) { m.chLocal = (m.chLocal || 0) + 1; st.feed.unshift(`${hhmmss()}  node ${lab(node)} changed parent ${lab(nodeByLow(old) ?? "?")} → ${lab(nodeByLow(p) ?? "?")}`); }
      if (p !== (m.pLow || 0)) {
        m.parent = null; m.pLow = p;
        if (!switched && p && !before) st.feed.unshift(`${hhmmss()}  node ${lab(node)} joined, parent ${lab(nodeByLow(p) ?? "?")}`);
        else if (!switched && !p && before) st.feed.unshift(`${hhmmss()}  node ${lab(node)} lost its parent`);
      }
    } else if (ev === "CHILD") {
      const c = nodeByLow(+f.child); if (c == null) { st.seenFw.set(0, true); return; }
      const cm = M(c); if (!st.topo.has(c)) addMember(c, "node", "net");
      if (f.action === "add") { cm.parent = node; cm.pLow = 0; cm.last = ts; } else if (cm.parent === node) cm.parent = null;
    } else if (ev === "RDC") {
      const w = +f.wall; if (!w) return; const v = Math.min(100, 100 * ((+f.tx || 0) + (+f.rx || 0)) / w);
      if (f.node) tgt(+f.node, ts).rdc = v; else m.rdc = v;
    } else if (ev === "SELF") {
      const t = tgt(+f.node, ts); const low = +f.parent;
      if (low && low !== t.pLow && !(t.parent != null && (fwOfId(t.parent) & 255) === low)) { t.pLow = low; t.parent = null; }
      t.chRep = +f.changes;
    } else if (ev === "RX") {                                  // data packet delivered to the Border Router
      const t = tgt(+f.src, ts), id = st.fwm.get(+f.src) ?? "f" + f.src;
      t.got = t.got || new Set(); t.got.add(+f.seq); t.rxRoot = t.got.size; t.lastSeq = Math.max(t.lastSeq ?? -1, +f.seq);
      const d = +f.t - +f.txt; t.d = t.d || []; t.d.push(d); if (t.d.length > 300) t.d.shift();
      t.lat = t.d.map((x) => x - Math.min(...t.d));            // delay above this node's fastest packet (clocks of sender and root differ)
      if (t.lat.length > 200) t.lat.shift();
      pkt(id, true);
    }
    if (st.feed.length > 40) st.feed.length = 40;
  }
  function ingest(node, ts, text) {
    const D = text.match(/DDA,(\d+),(\d+),([A-Z0-9_]+)(?:,(.*))?$/);
    if (D) { dda(node, ts, +D[2], D[3], D[4] || ""); return; }
    const bm = text.match(/Node ID:\s*(\d+)/); if (bm) { learn(node, +bm[1]); return; }
    const pp = text.match(/[Pp]referred parent\W+(?:fe80::)?([0-9a-f:]*[0-9a-f])/);   // Contiki-NG shell "rpl-status" reply
    if (pp) { const g = pp[1].split(":").pop().padStart(4, "0").slice(-4); setParent(node, idFromShort(g)); M(node).pAt = Date.now(); }
    const t = text.indexOf("TB:"); if (t < 0) return;
    const rec = text.slice(t + 3).split(/\s+/)[0], f = kv(text.slice(t));
    const m = M(node); m.last = ts || Date.now() / 1000;
    if (rec === "BOOT") { m.booted = true; m.assoc = false; m.parent = null; if (st.pending.has(node) || st.topo.has(node)) addMember(node, st.pending.get(node) || undefined); }
    else if (rec === "ROOT") addMember(node, "root");
    else if (rec === "TX") { m.tx++; m.txMax = Math.max(m.txMax, +f.seq || 0); if (st.topo.has(node)) pkt(node, false); }
    else if (rec === "NOROUTE") m.noroute++;
    else if (rec === "RX") {                       // seen at the Border Router
      const src = +f.src; if (!Number.isFinite(src)) return;
      const s = M(src); s.got.add(+f.seq); s.rxRoot = s.got.size; s.lat.push(+f.lat_slots * SLOT_MS); if (s.lat.length > 200) s.lat.shift(); s.hops = +f.hops;
      if (st.topo.has(src)) pkt(src, true);
    } else if (rec === "STAT") {
      m.assoc = f.assoc === "1"; m.rank = +f.rank; m.txMax = Math.max(m.txMax, (+f.tx_seq || 0) - 1);
      const p = idFromShort(f.parent); if (p != null) m.pAt = Date.now();
      if (p !== m.parent) { if (m.parent != null || p != null) { if (m.parent != null && p != null) { m.changes++; st.feed.unshift(`${hhmmss()}  node ${node} changed parent ${m.parent} → ${p}`); } else if (p != null) st.feed.unshift(`${hhmmss()}  node ${node} selected parent ${p} (rank ${f.rank})`); } m.parent = p; if (p != null) m.parents.push(p); }
      const cur = { rx: +f.rx, tx: +f.tx, total: +f.total };
      if (m.prev && cur.total !== m.prev.total) { const d = (a, b) => (a - b + U32) % U32; m.rdc = 100 * (d(cur.rx, m.prev.rx) + d(cur.tx, m.prev.tx)) / d(cur.total, m.prev.total); }
      else if (!m.prev && cur.total) m.rdc = 100 * (cur.rx + cur.tx) / cur.total;
      m.prev = cur;
      if (!st.topo.has(node) && (m.assoc || f.coord === "1")) addMember(node, f.coord === "1" ? "root" : "node");
      if (f.coord === "1") addMember(node, "root");
    }
    if (st.feed.length > 40) st.feed.length = 40;
  }
  // parent shown in the topology: TB:STAT / rpl-status answer first, else a 1-hop packet at the BR proves the parent is the BR
  function par(id) {
    const m = st.m.get(id), r = root(); if (!m || id === r) return null;
    if (m.parent != null) return m.parent;
    if (m.pLow) { const p = nodeByLow(m.pLow); if (p != null && p !== id) return p; }
    return m.hops === 1 && r != null ? r : null;
  }
  const pdr = (id) => { const m = st.m.get(id); if (!m || !m.got) return null; const sent = Math.max(m.txMax + 1, m.tx, m.got.size ? Math.max(...m.got) + 1 : 0); return sent ? Math.min(100, 100 * m.got.size / sent) : null; };
  const changesOf = (m) => Math.max(m.changes || 0, m.chLocal || 0, m.chRep ? m.chRep - 1 : 0);
  const avg = (a) => (a.length ? a.reduce((x, y) => x + y, 0) / a.length : null);
  const f1 = (v, u = "") => (v == null || Number.isNaN(v) ? "–" : `${v.toFixed(1)}${u}`);
  function hopsOf(id) { let h = 0, c = id, seen = new Set(); const r = root(); while (c !== r) { const p = par(c); if (p == null || seen.has(c)) return null; seen.add(c); c = p; h++; } return h; }
  function chain(id) { const out = [id], seen = new Set([id]); let c = id; const r = root(); while (c !== r) { const p = par(c); if (p == null || seen.has(p)) return null; out.push(p); seen.add(p); c = p; } return out; }

  // ------------------------------------------------------------ public hooks
  W.init = (ctx) => { C = ctx; load(); clearInterval(st.timer); st.timer = setInterval(tick, 1000); subAll(); };
  function learnEui() { for (const n of C.S.nodes.values()) { const h = (n.eui64 || "").replace(/[^0-9a-f]/gi, ""); if (h.length >= 4) { const f = parseInt(h.slice(-4), 16); if (f) learn(n.id, f); } } }
  function subAll() {
    const ids = [...C.S.nodes.values()].filter(C.canUse).map((n) => n.id);
    C.S.logNodes = new Set(ids); C.subscribeLogs();
    for (const id of ids) if (!st.logKnown.has(id)) { st.logKnown.add(id); st.logSel.add(id); }   // newly reserved nodes show up in Live logs at once
    return ids;
  }
  W.onLog = (node, lines) => {
    for (const [ts, text] of lines) { ingest(node, ts, text); st.logs.push([node, ts, text]); }
    if (st.logs.length > 4000) st.logs.splice(0, st.logs.length - 3000);
    st.dirty = true;
  };
  W.onEvent = (ev) => {
    if (ev.type === "action" && ev.action === "flash" && st.pending.has(ev.node)) {
      const role = st.pending.get(ev.node); st.pending.delete(ev.node);
      if (ev.ok) { addMember(ev.node, role); st.m.delete(ev.node); } else st.feed.unshift(`${hhmmss()}  flash failed on node ${ev.node}: ${ev.error || "error"}`);
      if (C.S.page === "deploy") W.deploy($("#main"), true);
    }
    if (ev.type === "progress" && C.S.page === "deploy") { const el = $(`.wl-n[data-n="${ev.node}"] .wl-bar i`); if (el) el.style.width = `${ev.pct ?? 5}%`; }
  };

  // ------------------------------------------------------------ membership follows real node state (no log line needed)
  const ACTIVE_BAD = new Set(["offline", "absent", "off", "erased"]);
  let bad = new Map(), lastNodes = 0, lastProbe = 0, probeIx = 0;
  function reconcile() {
    learnEui();
    const sig = [...C.S.nodes.values()].filter(C.canUse).map((n) => n.id).sort((a, b) => a - b).join(",");
    if (sig !== st.mineSig) { const before = new Set(st.mineSig ? st.mineSig.split(",").map(Number) : []); st.mineSig = sig; const ids = subAll(); backfillNodes(ids.filter((i) => !before.has(i))); }
    const nowS = Date.now() / 1000;
    for (const [id, v] of [...st.topo]) if (v.v === "net" && !C.S.nodes.get(id)?.mine && nowS - (st.m.get(id)?.last || 0) > 180) removeMember(id, "not heard by the Border Router for 3 min");
    for (const n of C.S.nodes.values()) {
      const [s] = C.nodeState(n), id = n.id;
      const active = n.mine && !!n.fw_name && !ACTIVE_BAD.has(s);
      if (active && !st.topo.has(id)) {
        const role = st.pending.get(id) || (/root|border|\bbr\b/i.test(n.fw_name) ? "root" : "node");
        if (role !== "root" && root() == null && !st.pending.has(id) && ![...C.S.nodes.values()].some((x) => x.mine && /root|border|\bbr\b/i.test(x.fw_name || ""))) continue;
        addMember(id, role);
      }
      if (st.topo.has(id) && st.topo.get(id).v === "net" && !n.mine) continue;
      if (n.mine && st.topo.has(id) && st.topo.get(id).v === "net") st.topo.get(id).v = "own";
      if (st.topo.has(id)) {
        if (active) bad.delete(id);
        else { const k = (bad.get(id) || 0) + 1; bad.set(id, k);
          if (k >= 2) { const why = !n.mine ? "released" : s === "off" ? "powered off" : s === "erased" ? "erased" : "unreachable"; removeMember(id, why); } }
      }
    }
    for (const id of [...st.topo.keys()]) if (typeof id === "number" && !C.S.nodes.has(id)) removeMember(id, "removed");
  }
  function reconcileSoon() { setTimeout(() => { reconcile(); }, 300); }
  function removeMember(id, why) {
    st.topo.delete(id); st.m.delete(id); bad.delete(id); save(); st.topoDirty = true; if (st.pick === id) st.pick = null;
    st.feed.unshift(`${hhmmss()}  node ${lab(id)} ${why}, removed from topology`);
  }
  async function refreshNodes() { try { await C.loadNodes(); reconcile(); } catch (e) { /* ignore */ } }
  function probe() {   // ask joined nodes for their preferred parent through the Contiki-NG shell when no TB:STAT arrived recently
    const cand = [...st.topo].filter(([id, v]) => v.role !== "root" && Date.now() - (st.m.get(id)?.pAt || 0) > 20000);
    if (!cand.length) return; const id = cand[probeIx++ % cand.length][0];
    C.api("POST", "/api/nodes/actions", { action: "serial_write", nodes: [id], args: { line: "rpl-status" } }, { quiet: true }).catch(() => {});
    M(id).pAt = Date.now() - 10000;
  }

  // ------------------------------------------------------------ 1 s tick: logs + topology
  function tick() {
    if (!C.S.me) return;
    if (Date.now() - lastNodes > 2500) { lastNodes = Date.now(); refreshNodes(); }
    if (Date.now() - lastProbe > 6000) { lastProbe = Date.now(); probe(); }
    if (!C.S.wsOk) pollLogs();
    if (C.S.page === "logs") paintLogs();
    if (C.S.page === "topology") paintTopo();
    if (C.S.page === "deploy") { if (st.topoDirty) drawCanvas($("#wl-mini")); const f = $("#wl-feed"); if (f) f.innerHTML = st.feed.map(esc).join("<br>"); }
  }
  async function pollLogs() {   // fallback when the websocket is down: still refresh every second
    for (const id of C.S.logNodes) { try { const rows = await C.api("GET", `/api/nodes/${id}/logs?n=20`, undefined, { quiet: true }); const last = st.logs.filter((l) => l[0] === id).slice(-1)[0]?.[1] || 0; const fresh = rows.filter((r) => r[0] > last); if (fresh.length) W.onLog(id, fresh); } catch (e) { /* ignore */ } }
  }
  async function backfillNodes(ids) {
    await Promise.all(ids.map(async (id) => { try { const rows = await C.api("GET", `/api/nodes/${id}/logs?n=3000`, undefined, { quiet: true }); for (const [ts, text] of rows) ingest(id, ts, text); rows.slice(-200).forEach(([ts, text]) => st.logs.push([id, ts, text])); } catch (e) { /* ignore */ } }));
    st.logs.sort((a, b) => a[1] - b[1]); st.dirty = true;
  }
  async function backfill() { learnEui(); st.mineSig = [...C.S.nodes.values()].filter(C.canUse).map((n) => n.id).sort((a, b) => a - b).join(","); await backfillNodes(subAll()); st.feed = []; }
  W.backfill = backfill;
  W._dbg = { st, pdr, hopsOf, avg, layout, par, changesOf };

  // ------------------------------------------------------------ DEPLOY page
  W.deploy = async (main, quiet) => {
    if (!quiet) { await C.loadNodes(); await C.loadFirmware(); }
    const nodes = [...C.S.nodes.values()].filter(C.canUse).sort((a, b) => a.id - b.id);
    const r = root(); if (r == null) st.role = "root";
    const fws = C.S.firmware;
    if (!st.fw && fws.length) st.fw = (fws.find((f) => /root/i.test(f.name) && st.role === "root") || fws.find((f) => /node|collect/i.test(f.name) && st.role !== "root") || fws[0]).id;
    const step = r == null ? 1 : st.topo.size < 2 ? 2 : 3;
    main.innerHTML = `
      <div class="wl-hero"><div><h1>Deploy firmware</h1><p>Upload an image, choose its role, tap nodes and flash. Each flashed node appears in the topology.</p></div>
        <div class="wl-steps"><span class="wl-step ${step === 1 ? "on" : ""}">1 · Border Router</span><span class="wl-step ${step === 2 ? "on" : ""}">2 · First child</span><span class="wl-step ${step === 3 ? "on" : ""}">3 · Grow the network</span></div></div>
      <div class="wl-grid">
        <div class="wl-card"><h2>① Firmware</h2><div class="sub">Drop a file to upload and select it, or pick an existing image.</div>
          <label class="wl-drop" id="wl-drop">Drop ELF / HEX / BIN here or <u>browse</u><input type="file" id="wl-file" hidden><div class="small" id="wl-chosen"></div></label>
          <div class="wl-fw">${fws.map((f) => `<label><input type="radio" name="wlfw" value="${f.id}" ${st.fw === f.id ? "checked" : ""}> <b>${esc(f.name)}</b><small>${esc(f.family)} · ${Math.round(f.size / 1024)} KB</small></label>`).join("") || `<span class="muted">No firmware yet. Upload one above.</span>`}</div></div>
        <div class="wl-card"><h2>② Role &amp; nodes</h2><div class="sub">${r == null ? "Start with the Border Router (RPL root). It becomes the centre of the topology." : "Add child nodes one at a time or several together. They join the network on their own."}</div>
          <div class="wl-role"><button data-wl="role" data-v="root" class="${st.role === "root" ? "on" : ""}" ${r != null ? "disabled" : ""}>Border Router (root)</button><button data-wl="role" data-v="node" class="${st.role === "node" ? "on" : ""}" ${r == null ? "disabled" : ""}>Child node</button></div>
          <div class="wl-nodes">${nodes.map((n) => { const [s] = C.nodeState(n); const inT = st.topo.get(n.id); const pend = st.pending.has(n.id);
            return `<button class="wl-n ${st.sel.has(n.id) ? "sel" : ""} ${inT ? (inT.role === "root" ? "root" : "in") : ""} ${pend ? "busy" : ""}" data-wl="pick" data-n="${n.id}" ${["offline", "absent", "off"].includes(s) ? "disabled" : ""}>${n.id}<small>${inT ? (inT.role === "root" ? "BR" : "in topology") : esc(s)}</small>${pend ? `<div class="wl-bar"><i style="width:5%"></i></div>` : ""}</button>`; }).join("") || `<span class="muted">No nodes available. Reserve nodes first.</span>`}</div>
          <label class="small muted" style="display:block;margin-top:10px">Nodes are reserved for you automatically. Keep them for <select id="wl-hours"><option value="1">1 hour</option><option value="2">2 hours</option><option value="4">4 hours</option><option value="8">8 hours</option><option value="24">24 hours</option></select></label>
          <button class="primary wl-flash" data-wl="flash" ${st.fw && st.sel.size ? "" : "disabled"}>⚡ Flash ${st.sel.size || ""} ${st.role === "root" ? "Border Router" : "node" + (st.sel.size === 1 ? "" : "s")}</button>
          <div class="wl-feed" id="wl-feed">${st.feed.map(esc).join("<br>")}</div>
          <p class="small" style="margin-top:8px"><a href="/topology">Open full topology &amp; metrics →</a></p></div>
      </div>
      <div class="wl-card" style="margin-top:18px"><h2>③ Live topology</h2><div class="sub">Updates every second. Children appear as they are flashed and choose their parent.</div><div class="wl-canvas" id="wl-mini" style="min-height:380px"></div></div>`;
    drawCanvas($("#wl-mini"));
    const drop = $("#wl-drop"), file = $("#wl-file");
    const up = async (f) => { if (!f) return; $("#wl-chosen").textContent = `Uploading ${f.name}…`; const fd = new FormData(); fd.set("file", f); fd.set("name", f.name.replace(/\.[^.]+$/, "")); fd.set("public", "false");
      try { const x = await C.api("POST", "/api/firmware", fd); st.fw = x.id; C.toast(`Firmware ${x.name} stored (${x.family}).`); W.deploy($("#main")); } catch (e) { $("#wl-chosen").textContent = ""; C.toast(e.message, "err", 10000); } };
    file.onchange = () => up(file.files[0]);
    drop.ondragover = (e) => { e.preventDefault(); drop.classList.add("over"); }; drop.ondragleave = () => drop.classList.remove("over");
    drop.ondrop = (e) => { e.preventDefault(); drop.classList.remove("over"); up(e.dataTransfer.files[0]); };
    main.querySelectorAll("input[name=wlfw]").forEach((i) => { i.onchange = () => { st.fw = +i.value; }; });
  };

  document.addEventListener("click", async (e) => {
    const el = e.target.closest("[data-wl]"); if (!el || !C) return;
    const a = el.dataset.wl;
    if (a === "role") { st.role = el.dataset.v; st.sel.clear(); st.fw = null; W.deploy($("#main"), true); }
    else if (a === "pick") { const id = +el.dataset.n; if (st.role === "root") st.sel = new Set([id]); else if (st.sel.has(id)) st.sel.delete(id); else st.sel.add(id); W.deploy($("#main"), true); }
    else if (a === "flash") {
      const as = {}; for (const id of st.sel) { as[id] = st.fw; st.pending.set(id, st.role); }
      try {
        const picked = [...st.sel].map((id) => C.S.nodes.get(id)).filter(Boolean), admin = C.S.me.role === "admin";
        const taken = picked.filter((n) => n.reserved_by && !n.mine);
        if (taken.length && !admin) throw new Error(`In use: ${taken.map((n) => `node ${n.id} (${n.reserved_by})`).join(", ")}. Pick other nodes or ask them to release.`);
        const need = picked.filter((n) => !n.mine && !n.reserved_by).map((n) => n.id);
        if (need.length) { const hrs = +($("#wl-hours")?.value || 4); await C.api("POST", "/api/reservations", { nodes: need, duration_minutes: hrs * 60, purpose: "Deploy page" }); st.feed.unshift(`${hhmmss()}  reserved node(s) ${need.join(", ")} for you (${hrs} h)`); await C.loadNodes(); reconcileSoon(); }
        await C.api("POST", "/api/deployments", { assignments: as, verify: true, reset: true, erase_all: false }); st.feed.unshift(`${hhmmss()}  flashing ${[...st.sel].join(", ")}…`); st.sel.clear(); W.deploy($("#main"), true); }
      catch (err) { for (const id of Object.keys(as)) st.pending.delete(+id); C.toast(err.message, "err", 10000); W.deploy($("#main"), true); }
    } else if (a === "reset-topo") { if (confirm("Clear the topology view and start a new one? Nodes keep their firmware.")) { st.topo.clear(); st.m.clear(); st.feed = []; save(); paintTopo(true); } }
    } else if (a === "clear-firmware") { if (confirm("Clear firmware from ALL nodes and reset to 'connected'? This cannot be undone.")) { C.api("POST", "/api/nodes/clear-firmware", {}).then(() => { C.toast("Firmware cleared from all nodes"); st.topo.clear(); st.m.clear(); st.feed = []; save(); W.deploy($("#main"), true); paintTopo(true); }).catch(e => C.toast(e.message, "err", 10000)); }
    else if (a === "tsel") { st.pick = nid(el.dataset.n); paintTopo(); }
    else if (a === "lchip") { const id = +el.dataset.n; if (st.logSel.has(id)) st.logSel.delete(id); else st.logSel.add(id); el.classList.toggle("on"); st.dirty = true; paintLogs(true); }
    else if (a === "lall") { st.logSel = new Set(C.S.logNodes); W.logs($("#main"), true); }
    else if (a === "lnone") { st.logSel.clear(); W.logs($("#main"), true); }
    else if (a === "lpause") { st.paused = !st.paused; el.textContent = st.paused ? "Resume" : "Pause"; paintLogs(true); }
    else if (a === "lsave") { const rows = st.logs.filter(([n]) => st.logSel.has(n)); const txt = rows.map(([n, ts, t]) => `${new Date(ts * 1000).toISOString()}\t[node ${n}]\t${t}`).join("\n"); const u = URL.createObjectURL(new Blob([txt], { type: "text/plain" })); const l = document.createElement("a"); l.href = u; l.download = `live-view-${new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-")}.log`; l.click(); setTimeout(() => URL.revokeObjectURL(u), 2000); }
    else if (a === "lclear") { st.logs = []; paintLogs(true); }
  });

  // ------------------------------------------------------------ TOPOLOGY page
  W.topology = async (main) => {
    await C.loadNodes();
    main.innerHTML = `<div class="page-head"><h1>Topology</h1><span class="wl-live" id="wl-live">live · 1 s</span><span class="grow"></span><button data-wl="clear-firmware">Clear Firmware</button><button data-wl="reset-topo">New topology</button></div>
      <div class="wl-kpis" id="wl-kpis"></div>
      <div class="wl-topo"><div class="wl-canvas" id="wl-canvas"></div><div class="wl-card" style="overflow:auto"><h2>Per-node metrics</h2><div class="sub">Calculated automatically from node logs. PDR = packets received at the Border Router ÷ packets sent (sequence numbers). RDC = radio on-time ÷ total time. *Delay = time above that node\'s fastest packet; sender and root clocks differ, so it shows delay variation.</div><div id="wl-tbl"></div><h2 style="margin-top:14px">Network events</h2><div class="wl-feed" id="wl-ev" style="max-height:140px"></div></div></div>`;
    paintTopo(true);
  };
  // Tree layout: Border Router on top, every node directly under its own parent. Nodes without a parent wait in a "joining" row.
  function layout() {
    const r = root(), pos = new Map(), kids = new Map(), lone = [], NW = 100, LH = 110, TOP = 60;
    if (r == null) return { pos, W_: 760, H_: 460, depth: 0, kids, lone, TOP, LH };
    for (const id of st.topo.keys()) {
      if (id === r) continue; const p = par(id);
      if (p != null && st.topo.has(p) && hopsOf(id) != null) (kids.get(p) || kids.set(p, []).get(p)).push(id); else lone.push(id);
    }
    for (const a of kids.values()) a.sort(cmp);
    let slot = 0, depth = 0;
    const place = (id, d) => {
      depth = Math.max(depth, d); const ch = kids.get(id) || [];
      if (!ch.length) { pos.set(id, [slot++ * NW, TOP + d * LH]); return; }
      ch.forEach((c) => place(c, d + 1));
      const xs = ch.map((c) => pos.get(c)[0]); pos.set(id, [(Math.min(...xs) + Math.max(...xs)) / 2, TOP + d * LH]);
    };
    place(r, 0);
    lone.sort(cmp).forEach((id, i) => pos.set(id, [i * NW, TOP + (depth + 1) * LH + 10]));
    const xs = [...pos.values()].map((q) => q[0]), minX = Math.min(...xs), maxX = Math.max(...xs);
    const W_ = Math.max(760, maxX - minX + 220), off = (W_ - (maxX - minX)) / 2 - minX;
    for (const q of pos.values()) q[0] += off;
    const H_ = Math.max(460, TOP + (depth + (lone.length ? 1 : 0) + 1) * LH + 20);
    return { pos, W_, H_, depth, kids, lone, TOP, LH };
  }
  function paintTopo(force) {
    const cv = $("#wl-canvas"); if (!cv) return;
    const L = layout(), r = root(), ids = [...st.topo.keys()];
    const joined = ids.filter((i) => i !== r && par(i) != null).length, kids = ids.length - (r != null ? 1 : 0);
    const allLat = ids.flatMap((i) => st.m.get(i)?.lat || []), pd = ids.filter((i) => i !== r).map(pdr).filter((v) => v != null);
    const rd = ids.map((i) => st.m.get(i)?.rdc).filter((v) => v != null);
    $("#wl-kpis").innerHTML = [[`${joined}/${kids}`, "Children joined"], [f1(avg(pd), "%"), "Network PDR"], [f1(avg(allLat), " ms"), "Mean delay*"], [f1(avg(rd), "%"), "Mean RDC"],
      [ids.reduce((s, i) => s + changesOf(st.m.get(i) || {}), 0), "Parent changes"], [r != null ? `${st.m.get(r)?.rxRoot ?? 0}` : "–", "BR rx (last src)"]].map(([v, l]) => `<div class="wl-kpi"><b>${v}</b><span>${l}</span></div>`).join("");
    const br = r != null ? ids.filter((i) => i !== r).reduce((s, i) => s + (st.m.get(i)?.got.size || 0), 0) : 0;
    if (r != null) $("#wl-kpis").lastChild.innerHTML = `<b>${br}</b><span>Packets at BR</span>`;
    if (st.topoDirty || force) { drawCanvas($("#wl-canvas")); st.topoDirty = false; }
    $("#wl-tbl").innerHTML = ids.length ? `<table class="wl-tbl"><thead><tr><th>Node</th><th>Parent</th><th>Hops</th><th>PDR</th><th title="Delay above this node's fastest packet (sender and root clocks differ)">Delay ms*</th><th>Δparent</th><th>RDC</th></tr></thead><tbody>${ids.map((id) => { const m = st.m.get(id) || M(id), isR = id === r;
      return `<tr class="${st.pick === id ? "sel" : ""}" data-wl="tsel" data-n="${id}" style="cursor:pointer"><td><b>${lab(id)}</b> ${isR ? `<span class="wl-pill r">BR</span>` : par(id) == null ? `<span class="wl-pill s">joining</span>` : `<span class="wl-pill">joined</span>`}</td>
      <td>${isR ? "–" : lab(par(id) ?? "–")}</td><td>${isR ? 0 : hopsOf(id) ?? "–"}</td><td>${isR ? "–" : f1(pdr(id), "%")}</td><td>${isR ? "–" : f1(avg(m.lat))}</td><td>${isR ? "–" : changesOf(m)}</td><td>${f1(m.rdc, "%")}</td></tr>`; }).join("")}</tbody></table>` : `<span class="muted">Waiting for the first node.</span>`;
    $("#wl-ev").innerHTML = st.feed.map(esc).join("<br>");
  }
  function drawCanvas(cv) {
    if (!cv) return;
    const L = layout(), r = root(), ids = [...st.topo.keys()];
    let svg = `<svg viewBox="0 0 ${L.W_} ${L.H_}" preserveAspectRatio="xMidYMid meet" style="width:100%;height:100%"><defs><linearGradient id="wlg" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#2F7BF0"/><stop offset=".55" stop-color="#7B2FD6"/><stop offset="1" stop-color="#C026D3"/></linearGradient></defs>`;
    if (r != null) {
      for (let d = 0; d <= L.depth; d++) svg += `<text class="wl-lvl" x="14" y="${L.TOP + d * L.LH + 4}">${d === 0 ? "Border Router" : "Hop " + d}</text>`;
      if (L.lone.length) svg += `<text class="wl-lvl" x="14" y="${L.TOP + (L.depth + 1) * L.LH + 14}">Joining (no parent yet)</text>`;
    }
    for (const [pid, ch] of L.kids || []) for (const id of ch) {
      const a = L.pos.get(pid), b = L.pos.get(id); if (!a || !b) continue;
      const ra = pid === r ? 30 : 23, my = (a[1] + b[1]) / 2;
      svg += `<path class="wl-edge" fill="none" d="M${a[0]},${a[1] + ra} C${a[0]},${my} ${b[0]},${my} ${b[0]},${b[1] - 23}"/>`;
    }
    for (const id of ids) { const [x, y] = L.pos.get(id) || [0, 0], isR = id === r, m = st.m.get(id), s = isR ? "BR" : par(id) != null ? `rank ${m.rank}` : "joining…";
      svg += `<g class="wl-node ${isR ? "root" : par(id) == null ? "search" : ""} ${st.pick === id ? "sel" : ""}" data-wl="tsel" data-n="${id}" style="transform-origin:${x}px ${y}px"><circle class="b" cx="${x}" cy="${y}" r="${isR ? 30 : 23}"/><text x="${x}" y="${y + 5}">${lab(id)}</text><text class="s" x="${x}" y="${y + (isR ? 46 : 38)}">${s}</text></g>`; }
    const now = Date.now(); st.pkts = st.pkts.filter((p) => now - p.t < 1100);
    for (const p of st.pkts) { const ch = chain(p.id); if (!ch || ch.length < 2) continue; const pts = (p.up ? ch : [ch[0], ch[1]]).map((i) => L.pos.get(i)).filter(Boolean); if (pts.length < 2) continue;
      svg += `<circle class="wl-pkt ${p.up ? "" : "up"}" r="5"><animateMotion dur="${0.35 * (pts.length - 1) + 0.2}s" fill="freeze" path="M${pts.map((q) => q.join(",")).join(" L")}"/></circle>`; }
    cv.innerHTML = svg + `</svg>` + (ids.length ? "" : `<div class="wl-empty"><b>No topology yet</b>Flash a Border Router first on the <a href="/deploy">Deploy</a> page.<br>Child nodes appear here one by one as they are flashed and pick their parent.</div>`);
  }
  const pkt = (id, up) => { st.pkts.push({ id, up, t: Date.now() }); };

  // ------------------------------------------------------------ SAVED LOGS page (automatic server-side archive)
  W.archive = async (main) => {
    let d; try { d = await C.api("GET", "/api/archive"); } catch (e) { main.innerHTML = `<p class="muted">${esc(e.message)}</p>`; return; }
    const days = [...new Set(d.nodes.flatMap((n) => n.days.map((x) => x.day)))].sort().reverse();
    const kb = (b) => (b > 1048576 ? `${(b / 1048576).toFixed(1)} MB` : `${Math.max(1, Math.round(b / 1024))} KB`);
    main.innerHTML = `<div class="wl-hero"><div><h1>Saved logs</h1><p>Every line from every node is saved automatically on the server, one file per node per day. Nothing is lost when a node is switched off or nobody has the page open.${d.retention_days ? ` Files are kept for ${d.retention_days} days.` : " Files are kept until you delete them."}</p></div>
        <div class="wl-steps"><a class="wl-step on" href="/api/archive.zip" download>⬇ Download everything (zip)</a></div></div>
      ${days.length ? days.map((day) => `<div class="wl-card" style="margin-bottom:14px"><div style="display:flex;gap:12px;align-items:center;flex-wrap:wrap"><h2 style="margin:0">${esc(day)}</h2><span class="grow"></span><a href="/api/archive.zip?day=${day}" download><button>⬇ All nodes, this day (zip)</button></a></div>
        <div class="wl-nodes" style="margin-top:12px">${d.nodes.filter((n) => n.days.some((x) => x.day === day)).map((n) => { const x = n.days.find((q) => q.day === day);
          return `<a href="/api/archive/${n.node}/${day}" download style="text-decoration:none"><div class="wl-n">${n.node}<small>${kb(x.size)} ⬇</small></div></a>`; }).join("")}</div></div>`).join("")
        : `<div class="wl-card"><p class="muted">No saved logs yet. They appear here as soon as any node prints something.</p></div>`}`;
  };

  // ------------------------------------------------------------ LOGS page (refresh every second)
  W.logs = async (main, quiet) => {
    if (!quiet) await C.loadNodes();
    const usable = [...C.S.nodes.values()].filter(C.canUse);
    if (!st.logSel.size) st.logSel = new Set(usable.map((n) => n.id));
    main.innerHTML = `<div class="page-head"><h1>Live logs</h1><span class="wl-live" id="wl-live">live · 1 s</span><span class="grow"></span>
      <input id="wl-filter" placeholder="Filter: text or /regex/" style="width:220px" value="${esc(st.filter)}"><button data-wl="lpause">${st.paused ? "Resume" : "Pause"}</button><button data-wl="lclear">Clear</button><button data-wl="lsave">Save view</button><a href="/archive"><button>All saved logs</button></a></div>
      <div class="chips" style="margin-bottom:10px"><button data-wl="lall">All</button><button data-wl="lnone">None</button> ${usable.map((n) => `<button class="chip ${st.logSel.has(n.id) ? "on" : ""}" data-wl="lchip" data-n="${n.id}">${n.id}</button>`).join("")}</div>
      <div class="wl-log" id="wl-log"></div>`;
    const lg = $("#wl-log"); lg.onscroll = () => { st.stick = lg.scrollTop + lg.clientHeight > lg.scrollHeight - 30; };
    $("#wl-filter").oninput = (e) => { st.filter = e.target.value; paintLogs(true); };
    st.stick = true; paintLogs(true);
  };
  const hue = (n) => (n * 47) % 360;
  function paintLogs(force) {
    const el = $("#wl-log"); if (!el) return;
    const live = $("#wl-live"); if (live) { live.className = `wl-live ${st.paused ? "off" : ""}`; live.textContent = st.paused ? "paused" : (C.S.wsOk ? "live · 1 s" : "live · polling 1 s"); }
    if (st.paused || (!st.dirty && !force)) return; st.dirty = false;
    let re = null; const q = st.filter.trim(); if (q) { try { re = q.startsWith("/") && q.lastIndexOf("/") > 0 ? new RegExp(q.slice(1, q.lastIndexOf("/")), "i") : null; } catch (e) { re = null; } }
    const rows = st.logs.filter(([n, , t]) => st.logSel.has(n) && (!q || (re ? re.test(t) : t.toLowerCase().includes(q.toLowerCase())))).slice(-500);
    el.innerHTML = rows.map(([n, ts, t]) => `<div><span class="t">${new Date(ts * 1000).toTimeString().slice(0, 8)}</span> <span class="n" style="color:hsl(${hue(n)} 80% 72%)">[${n}]</span> ${esc(t)}</div>`).join("");
    if (st.stick) el.scrollTop = el.scrollHeight;
  }
})();
