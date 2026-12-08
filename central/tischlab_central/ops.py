"""Node operations, deployments and reservations."""
from __future__ import annotations

import asyncio
import json
import time
from typing import Callable

from .config import BOARDS
from .hub import GatewayError

ACTIONS = {
    "flash": "Program firmware (optionally verify, reset)",
    "verify": "Compare node flash with a firmware image",
    "erase": "Mass-erase the node flash",
    "reset": "Reset the CPU (OpenOCD 'reset run')",
    "halt": "Halt the CPU and keep it halted",
    "resume": "Resume a halted CPU",
    "reset_hold": "Hold the chip in reset through the XDS110 nRESET line",
    "reset_release": "Release a held reset and start the firmware",
    "power_off": "Switch off the USB port (node and debugger lose power)",
    "power_on": "Switch the USB port back on",
    "power_cycle": "Switch the USB port off and on",
    "read_eui64": "Read the factory IEEE 802.15.4 address over JTAG",
    "serial_write": "Send a line to the node UART (e.g. Contiki-NG shell)",
}


class AccessError(Exception):
    pass


class Ops:
    def __init__(self, db, hub, bus, settings):
        self.db = db
        self.hub = hub
        self.bus = bus
        self.settings = settings

    # -- lookups -------------------------------------------------------------
    def node(self, node_id: int) -> dict:
        row = self.db.one("SELECT * FROM nodes WHERE id=?", node_id)
        if not row:
            raise ValueError(f"unknown node {node_id}")
        return row

    def firmware(self, fw_id: int) -> dict:
        row = self.db.one("SELECT * FROM firmware WHERE id=? AND deleted=0", fw_id)
        if not row:
            raise ValueError(f"unknown firmware {fw_id}")
        return row

    def firmware_visible(self, fw: dict, user: dict) -> bool:
        return user["role"] == "admin" or fw["public"] or fw["owner_id"] == user["id"]

    # -- reservations ----------------------------------------------------------
    def reservations_at(self, at: float | None = None) -> list[dict]:
        at = time.time() if at is None else at
        rows = self.db.q("SELECT * FROM reservations WHERE status='active' AND start_ts<=? AND end_ts>?",
                         at, at)
        for r in rows:
            r["nodes"] = json.loads(r["node_ids"])
        return rows

    def owners(self, at: float | None = None) -> dict[int, dict]:
        out = {}
        for r in self.reservations_at(at):
            for n in r["nodes"]:
                out[n] = r
        return out

    def check_access(self, user: dict, node_ids: list[int]) -> None:
        if user["role"] == "admin":
            return
        owners = self.owners()
        denied = [n for n in node_ids if owners.get(n, {}).get("user_id") != user["id"]]
        if denied:
            raise AccessError(f"you have no active reservation for node(s) {denied}")
        disabled = [r["id"] for r in self.db.q(
            f"SELECT id FROM nodes WHERE enabled=0 AND id IN ({','.join('?' * len(node_ids))})",
            *node_ids)] if node_ids else []
        if disabled:
            raise AccessError(f"node(s) {disabled} are in maintenance")

    def conflicts(self, node_ids: list[int], start: float, end: float,
                  exclude: int | None = None) -> list[dict]:
        rows = self.db.q("SELECT * FROM reservations WHERE status='active' AND start_ts<? AND end_ts>?",
                         end, start)
        out = []
        for r in rows:
            if exclude and r["id"] == exclude:
                continue
            common = sorted(set(json.loads(r["node_ids"])) & set(node_ids))
            if common:
                out.append({"reservation": r["id"], "user_id": r["user_id"], "nodes": common,
                            "start": r["start_ts"], "end": r["end_ts"]})
        return out

    def create_reservation(self, user: dict, node_ids: list[int], start: float, end: float,
                           purpose: str = "", experiment_id: int | None = None,
                           owner_id: int | None = None) -> int:
        now = time.time()
        node_ids = sorted(set(int(n) for n in node_ids))
        if not node_ids:
            raise ValueError("no nodes selected")
        if end <= start:
            raise ValueError("reservation end must be after its start")
        if end <= now:
            raise ValueError("reservation ends in the past")
        if user["role"] != "admin":
            if start < now - 300:
                raise ValueError("reservation cannot start in the past")
            if (end - start) / 3600 > self.settings.max_reservation_hours:
                raise ValueError(f"reservations are limited to "
                                 f"{self.settings.max_reservation_hours:g} hours")
        known = {r["id"]: r for r in self.db.q("SELECT id, enabled FROM nodes")}
        missing = [n for n in node_ids if n not in known]
        if missing:
            raise ValueError(f"unknown node(s) {missing}")
        disabled = [n for n in node_ids if not known[n]["enabled"]]
        if disabled and user["role"] != "admin":
            raise ValueError(f"node(s) {disabled} are in maintenance")
        with self.db.tx():
            clash = self.conflicts(node_ids, start, end)
            if clash:
                raise ValueError("overlaps existing reservation(s): " + "; ".join(
                    f"#{c['reservation']} nodes {c['nodes']}" for c in clash))
            rid = self.db.x(
                "INSERT INTO reservations(user_id, start_ts, end_ts, node_ids, purpose, status,"
                " experiment_id, created_at) VALUES (?,?,?,?,?, 'active', ?, ?)",
                owner_id or user["id"], start, end, json.dumps(node_ids), purpose,
                experiment_id, now)
        self.db.event("reservation", f"reservation {rid} created for nodes {node_ids}",
                      user_id=user["id"], data={"reservation": rid})
        self.bus.publish({"type": "reservation", "id": rid})
        return rid

    # -- actions -----------------------------------------------------------------
    def _firmware_args(self, fw: dict) -> dict:
        return {"firmware_id": fw["id"], "sha256": fw["sha256"], "format": fw["format"],
                "size": fw["size"], "filename": fw["filename"],
                "url": f"/api/gateway/firmware/{fw['sha256']}"}

    async def run(self, node_id: int, action: str, args: dict | None = None, *,
                  user_id: int | None = None, experiment_id: int | None = None,
                  progress: Callable[[dict], None] | None = None) -> dict:
        t_start = time.time()
        out = {"node": node_id, "action": action, "ok": False, "error": None, "data": {},
               "t_start": t_start}
        try:
            if action not in ACTIONS:
                raise ValueError(f"unknown action {action!r}")
            node = self.node(node_id)
            a = dict(args or {})
            if action in ("flash", "verify"):
                fw = self.firmware(int(a.get("firmware_id", 0)))
                family = BOARDS.get(node["board"], {}).get("family")
                if fw["family"] != family:
                    raise ValueError(f"firmware '{fw['name']}' targets {fw['family']}, node "
                                     f"{node_id} is a {node['board']} ({family})")
                a.update(self._firmware_args(fw))
            if action == "serial_write":
                line = str(a.get("line", ""))
                if len(line) > 512 or any(ord(c) < 32 and c != "\t" for c in line):
                    raise ValueError("serial line must be printable and at most 512 characters")
                a = {"line": line}
            if action in ("power_off", "power_on", "power_cycle"):
                a.setdefault("hub_location", node["hub_location"])
                a.setdefault("hub_port", node["hub_port"])
            timeout = float(self.settings.timeouts.get(action, 60))
            res = await self.hub.call(node["gateway_id"], action, node_id, a,
                                      timeout=timeout, progress=progress)
            out.update(ok=bool(res.get("ok")), error=res.get("error"), data=res.get("data") or {})
            if out["ok"]:
                self._after(node_id, action, a, out["data"])
        except (ValueError, GatewayError) as e:
            out["error"] = str(e)
        out["t_end"] = time.time()
        out["duration"] = round(out["t_end"] - t_start, 3)
        self.db.event("action", f"{action} node {node_id}: " + ("ok" if out["ok"] else str(out["error"])),
                      user_id=user_id, node_id=node_id, experiment_id=experiment_id,
                      data={"action": action, "ok": out["ok"], "error": out["error"],
                            "duration": out["duration"]})
        self.bus.publish({"type": "action", "node": node_id, "action": action, "ok": out["ok"],
                          "error": out["error"]})
        return out

    def _after(self, node_id: int, action: str, args: dict, data: dict) -> None:
        if action == "flash":
            self.db.x("UPDATE nodes SET current_fw_id=?, current_fw_sha=?, fw_flashed_at=? WHERE id=?",
                      args["firmware_id"], args["sha256"], time.time(), node_id)
        elif action == "erase":
            self.db.x("UPDATE nodes SET current_fw_id=NULL, current_fw_sha='', fw_flashed_at=? "
                      "WHERE id=?", time.time(), node_id)
        elif action == "read_eui64" and data.get("eui64"):
            self.db.x("UPDATE nodes SET eui64=? WHERE id=?", data["eui64"], node_id)

    async def run_many(self, node_ids: list[int], action: str, args: dict | None = None,
                       per_node: dict[int, dict] | None = None, **kw) -> dict[int, dict]:
        node_ids = list(dict.fromkeys(int(n) for n in node_ids))
        coros = [self.run(n, action, {**(args or {}), **((per_node or {}).get(n, {}))}, **kw)
                 for n in node_ids]
        results = await asyncio.gather(*coros, return_exceptions=True)
        out = {}
        for n, r in zip(node_ids, results):
            out[n] = r if isinstance(r, dict) else {"node": n, "action": action, "ok": False,
                                                    "error": repr(r), "data": {}}
        return out

    # -- deployments -------------------------------------------------------------------
    def new_deployment(self, user_id: int, assignments: dict[int, int], options: dict,
                       experiment_id: int | None = None) -> int:
        spec = {"assignments": {str(k): v for k, v in assignments.items()}, "options": options}
        return self.db.x("INSERT INTO deployments(user_id, experiment_id, status, created_at, spec_json)"
                         " VALUES (?,?, 'running', ?, ?)", user_id, experiment_id, time.time(),
                         json.dumps(spec))

    async def deploy(self, dep_id: int, assignments: dict[int, int], options: dict,
                     user_id: int, experiment_id: int | None = None) -> dict[int, dict]:
        def progress_for(node: int) -> Callable[[dict], None]:
            def cb(msg: dict) -> None:
                self.bus.publish({"type": "progress", "deployment": dep_id, "node": node,
                                  "stage": msg.get("stage"), "pct": msg.get("pct"),
                                  "msg": msg.get("msg")})
            return cb

        args = {"verify": bool(options.get("verify", True)),
                "reset": bool(options.get("reset", True)),
                "erase_all": bool(options.get("erase_all", False))}
        coros = [self.run(n, "flash", dict(args, firmware_id=fw), user_id=user_id,
                          experiment_id=experiment_id, progress=progress_for(n))
                 for n, fw in assignments.items()]
        results = await asyncio.gather(*coros, return_exceptions=True)
        out = {}
        for n, r in zip(assignments, results):
            out[n] = r if isinstance(r, dict) else {"node": n, "ok": False, "error": repr(r)}
        n_ok = sum(1 for r in out.values() if r.get("ok"))
        status = "completed" if n_ok == len(out) else ("partial" if n_ok else "failed")
        self.db.x("UPDATE deployments SET status=?, finished_at=?, results_json=? WHERE id=?",
                  status, time.time(), json.dumps({str(k): v for k, v in out.items()}), dep_id)
        self.bus.publish({"type": "deployment", "id": dep_id, "status": status,
                          "ok": n_ok, "total": len(out)})
        return out
