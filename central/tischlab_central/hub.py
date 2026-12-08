"""Gateway hub (persistent WebSocket per gateway), event bus and log store.

Wire protocol (JSON text frames). Gateway -> central:
  hello       {gateway, agent_version, openocd, uhubctl, kernel, python, hostname}
  probes      {probes: [{serial, usb_path, tty, hub_location, hub_port, product}]}
  node_state  {node, state: {present, tty, serial_open, power, cpu, busy, error}}
  serial      {lines: [[node, unix_ts, text], ...]}
  progress    {id, node, stage, pct?, msg?}
  result      {id, ok, data?, error?, duration}
  pong        {}
Central -> gateway:
  config      {nodes: [{node, serial, board, hub_location, hub_port}]}
  cmd         {id, action, node, args}
  ping        {}
"""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
import os
import time
from collections import Counter, defaultdict, deque
from typing import Any, Callable

from fastapi import WebSocket, WebSocketDisconnect

log = logging.getLogger("tischlab.hub")


# --------------------------------------------------------------------------
# Event bus: fan-out to browser WebSocket subscribers
# --------------------------------------------------------------------------
class Subscriber:
    def __init__(self, user: dict, maxsize: int = 5000):
        self.user = user
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=maxsize)
        self.log_nodes: set[int] = set()
        self.dropped = 0

    def offer(self, event: dict) -> None:
        try:
            self.queue.put_nowait(event)
        except asyncio.QueueFull:
            self.dropped += 1


class EventBus:
    def __init__(self) -> None:
        self.subs: set[Subscriber] = set()

    def publish(self, event: dict) -> None:
        for s in list(self.subs):
            s.offer(event)

    def publish_logs(self, node: int, lines: list) -> None:
        ev = {"type": "log", "node": node, "lines": lines}
        for s in list(self.subs):
            if node in s.log_nodes:
                s.offer(ev)


# --------------------------------------------------------------------------
# Log store: per-node ring buffers + per-context log files
# --------------------------------------------------------------------------
class LogStore:
    """Routes serial lines to the file of the experiment or reservation that
    owns the node at that moment. Lines from unreserved nodes stay in memory."""

    def __init__(self, ring_size: int, bus: EventBus):
        self.ring: dict[int, deque] = defaultdict(lambda: deque(maxlen=ring_size))
        self.bus = bus
        self.contexts: dict[int, tuple[str, int, str]] = {}  # node -> (kind, id, dir)
        self.files: dict[str, Any] = {}
        self.counts: Counter = Counter()  # (kind, id, node) -> lines written

    def set_context(self, node: int, ctx: tuple[str, int, str] | None) -> None:
        old = self.contexts.get(node)
        if old == ctx:
            return
        if old:
            self._close(os.path.join(old[2], f"node-{node:03d}.log"))
        if ctx:
            os.makedirs(ctx[2], exist_ok=True)
            self.contexts[node] = ctx
        else:
            self.contexts.pop(node, None)

    def _close(self, path: str) -> None:
        f = self.files.pop(path, None)
        if f:
            f.close()

    def close_all(self) -> None:
        for p in list(self.files):
            self._close(p)

    def ingest(self, lines: list) -> None:
        by_node: dict[int, list] = defaultdict(list)
        for item in lines:
            try:
                node, ts, text = int(item[0]), float(item[1]), str(item[2])
            except (ValueError, TypeError, IndexError):
                continue
            self.ring[node].append((ts, text))
            by_node[node].append((ts, text))
        for node, items in by_node.items():
            ctx = self.contexts.get(node)
            if ctx:
                path = os.path.join(ctx[2], f"node-{node:03d}.log")
                f = self.files.get(path)
                if f is None:
                    f = self.files[path] = open(path, "a", encoding="utf-8", buffering=1 << 16)
                f.write("".join(f"{ts:.6f}\t{text}\n" for ts, text in items))
                f.flush()
                self.counts[(ctx[0], ctx[1], node)] += len(items)
            self.bus.publish_logs(node, [[ts, text] for ts, text in items])

    def recent(self, node: int, n: int = 200) -> list:
        r = self.ring.get(node)
        return list(r)[-n:] if r else []


# --------------------------------------------------------------------------
# Gateway connections
# --------------------------------------------------------------------------
class GatewayError(Exception):
    pass


class GatewayConn:
    def __init__(self, ws: WebSocket, gw_id: str):
        self.ws = ws
        self.id = gw_id
        self.info: dict = {}
        self.connected_at = time.time()
        self.last_rx = time.time()
        self.pending: dict[str, asyncio.Future] = {}
        self.progress: dict[str, Callable[[dict], None]] = {}
        self.send_lock = asyncio.Lock()

    async def send(self, msg: dict) -> None:
        async with self.send_lock:
            await self.ws.send_text(json.dumps(msg))


class GatewayHub:
    def __init__(self, db, bus: EventBus, logs: LogStore):
        self.db = db
        self.bus = bus
        self.logs = logs
        self.conns: dict[str, GatewayConn] = {}
        self.live: dict[int, dict] = defaultdict(dict)
        self.probes: dict[str, list] = {}
        self._ids = itertools.count(1)

    # -- state ---------------------------------------------------------------
    def online(self, gw_id: str) -> bool:
        return gw_id in self.conns

    def node_live(self, node_id: int, gw_id: str) -> dict:
        st = dict(self.live.get(node_id, {}))
        st["gateway_online"] = self.online(gw_id)
        if not st["gateway_online"]:
            st["present"] = False
        return st

    def _set_live(self, node: int, state: dict) -> None:
        cur = self.live[node]
        cur.update(state)
        cur["updated"] = time.time()
        self.bus.publish({"type": "node", "node": node, "state": cur})

    def node_config(self, gw_id: str) -> list[dict]:
        rows = self.db.q("SELECT id, probe_serial, board, hub_location, hub_port, enabled FROM nodes "
                         "WHERE gateway_id=? ORDER BY id", gw_id)
        return [{"node": r["id"], "serial": r["probe_serial"], "board": r["board"],
                 "hub_location": r["hub_location"] or "", "hub_port": r["hub_port"],
                 "enabled": bool(r["enabled"])} for r in rows]

    async def push_config(self, gw_id: str) -> None:
        conn = self.conns.get(gw_id)
        if conn:
            await conn.send({"type": "config", "nodes": self.node_config(gw_id)})

    # -- RPC -------------------------------------------------------------------
    async def call(self, gw_id: str, action: str, node: int | None = None,
                   args: dict | None = None, timeout: float = 60.0,
                   progress: Callable[[dict], None] | None = None) -> dict:
        conn = self.conns.get(gw_id)
        if conn is None:
            raise GatewayError(f"gateway {gw_id} is offline")
        rid = f"r{next(self._ids)}"
        fut = asyncio.get_running_loop().create_future()
        conn.pending[rid] = fut
        if progress:
            conn.progress[rid] = progress
        try:
            await conn.send({"type": "cmd", "id": rid, "action": action, "node": node,
                             "args": args or {}})
            return await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError:
            raise GatewayError(f"{action} on node {node} timed out after {timeout:.0f} s") from None
        finally:
            conn.pending.pop(rid, None)
            conn.progress.pop(rid, None)

    # -- connection handling ---------------------------------------------------
    async def serve(self, ws: WebSocket, gw_id: str) -> None:
        old = self.conns.get(gw_id)
        if old:
            log.warning("gateway %s reconnected; dropping previous connection", gw_id)
            self._drop(old, "replaced by a new connection")
            try:
                await old.ws.close(code=4000)
            except Exception:
                pass
        conn = GatewayConn(ws, gw_id)
        self.conns[gw_id] = conn
        self.db.x("UPDATE gateways SET last_seen=? WHERE id=?", time.time(), gw_id)
        self.db.event("gateway", f"gateway {gw_id} connected")
        self.bus.publish({"type": "gateway", "gateway": gw_id, "online": True})
        await self.push_config(gw_id)
        try:
            while True:
                text = await ws.receive_text()
                conn.last_rx = time.time()
                try:
                    msg = json.loads(text)
                except json.JSONDecodeError:
                    continue
                await self._dispatch(conn, msg)
        except WebSocketDisconnect:
            pass
        finally:
            if self.conns.get(gw_id) is conn:
                self._drop(conn, "gateway disconnected")
                self.db.event("gateway", f"gateway {gw_id} disconnected")

    def _drop(self, conn: GatewayConn, reason: str) -> None:
        if self.conns.get(conn.id) is conn:
            del self.conns[conn.id]
        for fut in conn.pending.values():
            if not fut.done():
                fut.set_exception(GatewayError(f"gateway {conn.id}: {reason}"))
        self.db.x("UPDATE gateways SET last_seen=? WHERE id=?", time.time(), conn.id)
        self.bus.publish({"type": "gateway", "gateway": conn.id, "online": False})
        for r in self.db.q("SELECT id FROM nodes WHERE gateway_id=?", conn.id):
            self.bus.publish({"type": "node", "node": r["id"],
                              "state": self.node_live(r["id"], conn.id)})

    async def _dispatch(self, conn: GatewayConn, msg: dict) -> None:
        t = msg.get("type")
        if t == "serial":
            self.logs.ingest(msg.get("lines", []))
        elif t == "result":
            fut = conn.pending.get(msg.get("id"))
            if fut and not fut.done():
                fut.set_result(msg)
        elif t == "progress":
            cb = conn.progress.get(msg.get("id"))
            if cb:
                try:
                    cb(msg)
                except Exception:  # progress is best effort
                    log.exception("progress callback failed")
        elif t == "node_state":
            node = msg.get("node")
            if isinstance(node, int):
                self._set_live(node, msg.get("state", {}))
        elif t == "probes":
            self._update_probes(conn.id, msg.get("probes", []))
        elif t == "hello":
            conn.info = {k: v for k, v in msg.items() if k != "type"}
            self.db.x("UPDATE gateways SET info_json=? WHERE id=?", json.dumps(conn.info), conn.id)
        elif t == "pong":
            pass

    def _update_probes(self, gw_id: str, probes: list) -> None:
        self.probes[gw_id] = probes
        changed_gws = set()
        for p in probes:
            serial = p.get("serial")
            if not serial:
                continue
            row = self.db.one("SELECT id, gateway_id, hub_location, hub_port FROM nodes "
                              "WHERE probe_serial=?", serial)
            if not row:
                continue
            if row["gateway_id"] != gw_id:
                # The board was moved to another gateway: follow it.
                self.db.x("UPDATE nodes SET gateway_id=? WHERE id=?", gw_id, row["id"])
                self.db.event("inventory", f"node {row['id']} moved from {row['gateway_id']} to "
                              f"{gw_id}", node_id=row["id"])
                changed_gws.update({gw_id, row["gateway_id"]})
            loc, port = p.get("hub_location") or "", p.get("hub_port")
            if loc and (loc != row["hub_location"] or port != row["hub_port"]):
                self.db.x("UPDATE nodes SET hub_location=?, hub_port=? WHERE id=?",
                          loc, port, row["id"])
                changed_gws.add(gw_id)
        for g in changed_gws:
            asyncio.ensure_future(self.push_config(g))
        self.bus.publish({"type": "probes", "gateway": gw_id})

    def unassigned_probes(self) -> list[dict]:
        known = {r["probe_serial"] for r in self.db.q("SELECT probe_serial FROM nodes")}
        out = []
        for gw, probes in self.probes.items():
            for p in probes:
                if p.get("serial") not in known:
                    out.append(dict(p, gateway=gw))
        return out

    async def keepalive(self, idle_timeout: float) -> None:
        """Ping gateways and drop silent ones."""
        while True:
            await asyncio.sleep(10)
            now = time.time()
            for conn in list(self.conns.values()):
                if now - conn.last_rx > idle_timeout:
                    log.warning("gateway %s silent for %.0f s, closing", conn.id, now - conn.last_rx)
                    self._drop(conn, "keepalive timeout")
                    try:
                        await conn.ws.close(code=4001)
                    except Exception:
                        pass
                    continue
                try:
                    await conn.send({"type": "ping"})
                except Exception:
                    pass
