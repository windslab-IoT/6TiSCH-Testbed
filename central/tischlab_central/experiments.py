"""Experiment specification, scheduling, execution and archiving."""
from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import logging
import os
import random
import shutil
import time
import zipfile

from . import __version__
from .config import BOARDS

log = logging.getLogger("tischlab.experiments")

TIMELINE_ACTIONS = {"reset", "halt", "resume", "reset_hold", "reset_release", "power_off",
                    "power_on", "power_cycle", "serial_write", "flash", "erase", "mark",
                    "random_failures"}
START_MODES = {"reset", "power_cycle", "none"}
STOP_ACTIONS = {"none", "halt", "erase", "power_off", "reset_hold"}
FAILURE_MODES = {  # mode -> (fail action, recovery action)
    "power": ("power_off", "power_on"),
    "halt": ("halt", "resume"),
    "reset_hold": ("reset_hold", "reset_release"),
    "reset": ("reset", None),
}
ACTIVE = ("preparing", "running", "stopping")


class SpecError(ValueError):
    pass


def parse_time(v) -> float | None:
    if v in (None, "", "asap"):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        t = dt.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        raise SpecError(f"invalid start time {v!r} (use ISO 8601 or epoch seconds)") from None
    if t.tzinfo is None:
        t = t.astimezone()  # interpret as server local time
    return t.timestamp()


def expand_random_failures(ev: dict, nodes: list[int]) -> list[dict]:
    a = ev.get("args", {})
    mode = a.get("mode", "power")
    if mode not in FAILURE_MODES:
        raise SpecError(f"random_failures mode must be one of {sorted(FAILURE_MODES)}")
    seed = a.get("seed")
    if seed is None:
        raise SpecError("random_failures needs an explicit 'seed' (reproducibility)")
    rng = random.Random(int(seed))
    pool = [n for n in (a.get("nodes") or nodes) if n not in set(a.get("exclude", []))]
    count = int(a.get("count", 1))
    if count < 1 or count > len(pool):
        raise SpecError(f"random_failures count {count} does not fit {len(pool)} candidate nodes")
    victims = sorted(rng.sample(pool, count))
    lo, hi = a.get("window", [ev["at"], ev["at"]])
    duration = float(a.get("duration", 60))
    fail, recover = FAILURE_MODES[mode]
    out = []
    for v in victims:
        t_fail = round(rng.uniform(float(lo), float(hi)), 3)
        out.append({"at": t_fail, "action": fail, "nodes": [v], "args": {},
                    "origin": "random_failures", "seed": seed})
        if recover:
            out.append({"at": round(t_fail + duration, 3), "action": recover, "nodes": [v],
                        "args": {}, "origin": "random_failures", "seed": seed})
    return out


class ExperimentManager:
    def __init__(self, db, ops, logs, bus, hub, settings):
        self.db, self.ops, self.logs, self.bus, self.hub = db, ops, logs, bus, hub
        self.settings = settings
        self.tasks: dict[int, asyncio.Task] = {}
        self.cancel_flags: dict[int, asyncio.Event] = {}
        self.exp_nodes: dict[int, tuple[int, str]] = {}  # node -> (experiment, log dir)

    def exp_dir(self, exp_id: int) -> str:
        return self.settings.dir("experiments", f"{exp_id:05d}")

    # -- specification -----------------------------------------------------------
    def normalize(self, spec: dict, user: dict) -> dict:
        if not isinstance(spec, dict):
            raise SpecError("specification must be a JSON object")
        name = str(spec.get("name", "")).strip()
        if not name:
            raise SpecError("experiment needs a name")
        try:
            nodes = sorted({int(n) for n in spec.get("nodes", [])})
        except (TypeError, ValueError):
            raise SpecError("nodes must be a list of node IDs") from None
        if not nodes:
            raise SpecError("experiment needs at least one node")
        rows = {r["id"]: r for r in self.db.q("SELECT * FROM nodes")}
        unknown = [n for n in nodes if n not in rows]
        if unknown:
            raise SpecError(f"unknown node(s) {unknown}")
        duration = float(spec.get("duration", 0))
        max_s = self.settings.max_reservation_hours * 3600
        if not 10 <= duration <= max_s:
            raise SpecError(f"duration must be between 10 s and {max_s:.0f} s")
        opts = dict(spec.get("options") or {})
        o = {"verify": bool(opts.get("verify", True)),
             "erase_all": bool(opts.get("erase_all", False)),
             "start_mode": opts.get("start_mode", "reset"),
             "stop_action": opts.get("stop_action", "none"),
             "require_all": bool(opts.get("require_all", True))}
        if o["start_mode"] not in START_MODES:
            raise SpecError(f"start_mode must be one of {sorted(START_MODES)}")
        if o["stop_action"] not in STOP_ACTIONS:
            raise SpecError(f"stop_action must be one of {sorted(STOP_ACTIONS)}")

        fw_map: dict[str, int] = {}
        fw_spec = spec.get("firmware")
        if fw_spec:
            if "default" in fw_spec or "per_node" in fw_spec:
                default = fw_spec.get("default")
                per = {int(k): int(v) for k, v in (fw_spec.get("per_node") or {}).items()}
            else:  # normalized form {"<node>": firmware_id} (stored specs, clones)
                default = None
                per = {int(k): int(v) for k, v in fw_spec.items()}
            for n in nodes:
                fid = per.get(n, default)
                if fid is None:
                    raise SpecError(f"no firmware assigned to node {n}")
                fw_map[str(n)] = int(fid)
            for n, fid in fw_map.items():
                try:
                    fw = self.ops.firmware(fid)
                except ValueError as e:
                    raise SpecError(str(e)) from None
                if not self.ops.firmware_visible(fw, user):
                    raise SpecError(f"firmware {fid} is not visible to you")
                fam = BOARDS.get(rows[int(n)]["board"], {}).get("family")
                if fw["family"] != fam:
                    raise SpecError(f"firmware {fid} ({fw['family']}) does not fit node {n} ({fam})")

        timeline = []
        for i, ev in enumerate(spec.get("timeline") or []):
            if not isinstance(ev, dict):
                raise SpecError(f"timeline entry {i} must be an object")
            action = ev.get("action")
            if action not in TIMELINE_ACTIONS:
                raise SpecError(f"timeline entry {i}: unknown action {action!r}")
            at = float(ev.get("at", -1))
            if not 0 <= at <= duration:
                raise SpecError(f"timeline entry {i}: 'at' must be within 0..{duration:g} s")
            e = {"at": at, "action": action, "args": dict(ev.get("args") or {})}
            for keep in ("origin", "seed"):  # provenance of expanded random failures
                if keep in ev:
                    e[keep] = ev[keep]
            if action == "random_failures":
                # Every failure must also recover before the experiment (and its
                # reservation) ends, whatever the seed draws.
                a = e["args"]
                try:
                    lo, hi = (float(x) for x in a.get("window", [at, at]))
                    mode = a.get("mode", "power")
                    down = float(a.get("duration", 60)) if FAILURE_MODES.get(mode, ("", None))[1] else 0.0
                except (TypeError, ValueError):
                    raise SpecError(f"timeline entry {i}: random_failures needs window [from, to] "
                                    "and duration in seconds") from None
                if not 0 <= lo <= hi:
                    raise SpecError(f"timeline entry {i}: random_failures window must satisfy "
                                    "0 <= from <= to")
                if hi + down > duration:
                    raise SpecError(f"timeline entry {i}: a failure at the end of the window would "
                                    f"recover at {hi + down:g} s, after the experiment ends at "
                                    f"{duration:g} s; shorten args.window or args.duration")
                timeline += expand_random_failures(e, nodes)
                continue
            if action != "mark":
                ev_nodes = ev.get("nodes", nodes)
                ev_nodes = nodes if ev_nodes == "all" else sorted({int(n) for n in ev_nodes})
                outside = [n for n in ev_nodes if n not in nodes]
                if outside:
                    raise SpecError(f"timeline entry {i}: node(s) {outside} are not in the experiment")
                e["nodes"] = ev_nodes
            if action == "serial_write" and not e["args"].get("line"):
                raise SpecError(f"timeline entry {i}: serial_write needs args.line")
            if action == "flash":
                fw = self.ops.firmware(int(e["args"].get("firmware_id", 0)))
                for n in e["nodes"]:
                    fam = BOARDS.get(rows[n]["board"], {}).get("family")
                    if fw["family"] != fam:
                        raise SpecError(f"timeline entry {i}: firmware does not fit node {n}")
            timeline.append(e)
        timeline.sort(key=lambda e: e["at"])
        for idx, e in enumerate(timeline):
            e["index"] = idx
        return {"name": name, "description": str(spec.get("description", "")), "nodes": nodes,
                "duration": duration, "start": spec.get("start"), "firmware": fw_map,
                "options": o, "timeline": timeline,
                "seed_note": "random_failures entries are expanded at submission time",
                "format": "tischlab-experiment/1"}

    def submit(self, spec: dict, user: dict, parent_id: int | None = None) -> int:
        norm = self.normalize(spec, user)
        start = parse_time(norm["start"]) or (time.time() + 5)
        if start < time.time() - 60:
            raise SpecError("start time is in the past")
        prep = 300 if norm["firmware"] else 90
        end = start + prep + norm["duration"] + 60
        now = time.time()
        # An experiment runs inside the submitter's own reservation when one covers
        # all its nodes for the whole window; otherwise it gets its own reservation.
        clash = self.ops.conflicts(norm["nodes"], start, end)
        mine = [c for c in clash if c["user_id"] == user["id"]]
        if clash and len(mine) == len(clash):
            covering = [c for c in mine if c["start"] <= start and c["end"] >= end]
            covered = {n for c in covering for n in c["nodes"]}
            if covered != set(norm["nodes"]) or len(covering) != 1:
                raise SpecError("the experiment window only partly overlaps your reservation(s) "
                                f"{sorted(c['reservation'] for c in mine)}; extend the reservation "
                                "to cover start + 5 min preparation + duration, or pick other nodes")
        exp_id = self.db.x(
            "INSERT INTO experiments(user_id, name, description, spec_json, status, created_at,"
            " scheduled_start, parent_id) VALUES (?,?,?,?, 'scheduled', ?,?,?)",
            user["id"], norm["name"], norm["description"], json.dumps(norm), now, start, parent_id)
        if clash and len(mine) == len(clash):
            rid = covering[0]["reservation"]
        else:
            try:
                rid = self.ops.create_reservation(user, norm["nodes"], start, end,
                                                  purpose=f"experiment #{exp_id}: {norm['name']}",
                                                  experiment_id=exp_id)
            except ValueError as e:
                self.db.x("DELETE FROM experiments WHERE id=?", exp_id)
                raise SpecError(str(e)) from None
        self.db.x("UPDATE experiments SET reservation_id=? WHERE id=?", rid, exp_id)
        self.db.event("experiment", f"experiment {exp_id} scheduled", user_id=user["id"],
                      experiment_id=exp_id)
        self.bus.publish({"type": "experiment", "id": exp_id, "status": "scheduled"})
        return exp_id

    def cancel(self, exp_id: int, user: dict) -> str:
        exp = self.db.one("SELECT * FROM experiments WHERE id=?", exp_id)
        if not exp:
            raise SpecError("unknown experiment")
        if user["role"] != "admin" and exp["user_id"] != user["id"]:
            raise PermissionError("not your experiment")
        if exp["status"] == "scheduled":
            self._finish_reservation(exp, "cancelled")
            self._set(exp_id, status="cancelled", ended_at=time.time())
            return "cancelled"
        if exp["status"] in ACTIVE:
            flag = self.cancel_flags.get(exp_id)
            if flag:
                flag.set()
            return "stopping"
        raise SpecError(f"experiment is already {exp['status']}")

    # -- helpers ---------------------------------------------------------------------
    def _set(self, exp_id: int, **fields) -> None:
        cols = ", ".join(f"{k}=?" for k in fields)
        self.db.x(f"UPDATE experiments SET {cols} WHERE id=?", *fields.values(), exp_id)
        if "status" in fields:
            self.bus.publish({"type": "experiment", "id": exp_id, "status": fields["status"]})

    def _finish_reservation(self, exp: dict, status: str = "released") -> None:
        """End the reservation the experiment created (not a user's own reservation)."""
        rid = exp.get("reservation_id")
        if rid:
            self.db.x("UPDATE reservations SET status=?, end_ts=MIN(end_ts, ?) WHERE id=? AND "
                      "status='active' AND experiment_id=?", status, time.time(), rid, exp["id"])
            self.bus.publish({"type": "reservation", "id": rid})

    def refresh_contexts(self) -> None:
        owners = self.ops.owners()
        for r in self.db.q("SELECT id FROM nodes"):
            n = r["id"]
            if n in self.exp_nodes:
                exp_id, d = self.exp_nodes[n]
                ctx = ("experiment", exp_id, d)
            elif n in owners:
                rid = owners[n]["id"]
                ctx = ("reservation", rid, self.settings.dir("reservations", f"{rid:05d}", "logs"))
            else:
                ctx = None
            self.logs.set_context(n, ctx)

    def recover_after_restart(self) -> None:
        for e in self.db.q(f"SELECT * FROM experiments WHERE status IN {ACTIVE}"):
            self._set(e["id"], status="failed", ended_at=time.time(),
                      error="central server restarted while the experiment was running")
            self._finish_reservation(e)

    # -- scheduler -----------------------------------------------------------------------
    async def scheduler(self) -> None:
        last_ctx = 0.0
        while True:
            try:
                now = time.time()
                for e in self.db.q("SELECT id FROM experiments WHERE status='scheduled' AND "
                                   "scheduled_start<=?", now):
                    if e["id"] not in self.tasks:
                        self.tasks[e["id"]] = asyncio.ensure_future(self.run(e["id"]))
                for r in self.db.q("SELECT * FROM reservations WHERE status='active' AND end_ts<=?",
                                   now):
                    if r["experiment_id"] and r["experiment_id"] in self.tasks:
                        continue  # a running experiment releases its own reservation
                    self.db.x("UPDATE reservations SET status='released' WHERE id=?", r["id"])
                    self.bus.publish({"type": "reservation", "id": r["id"]})
                    asyncio.ensure_future(self._release_nodes(json.loads(r["node_ids"])))
                if now - last_ctx > 2:
                    self.refresh_contexts()
                    last_ctx = now
            except Exception:
                log.exception("scheduler iteration failed")
            await asyncio.sleep(1)

    async def _release_nodes(self, nodes: list[int]) -> None:
        action = self.settings.release_action
        if action == "none":
            return
        still = self.ops.owners()
        free = [n for n in nodes if n not in still]
        if free:
            res = await self.ops.run_many(free, action)
            bad = [n for n, r in res.items() if not r["ok"]]
            if bad:
                self.db.event("release", f"release action {action} failed on {bad}")

    # -- execution -----------------------------------------------------------------------------
    async def run(self, exp_id: int) -> None:
        exp = self.db.one("SELECT * FROM experiments WHERE id=?", exp_id)
        spec = json.loads(exp["spec_json"])
        d = self.exp_dir(exp_id)
        log_dir = os.path.join(d, "logs")
        os.makedirs(log_dir, exist_ok=True)
        cancel = self.cancel_flags[exp_id] = asyncio.Event()
        nodes: list[int] = spec["nodes"]
        opts = spec["options"]
        t0: float | None = None
        evf = open(os.path.join(d, "events.jsonl"), "a", encoding="utf-8")

        def event(kind: str, **data) -> None:
            ts = time.time()
            rec = {"ts": round(ts, 6), "t_rel": round(ts - t0, 6) if t0 else None, "kind": kind}
            rec.update(data)
            evf.write(json.dumps(rec) + "\n")
            evf.flush()

        def record_results(kind: str, results: dict, **extra) -> None:
            for n, r in results.items():
                event(kind, node=n, action=r.get("action"), ok=r.get("ok"), error=r.get("error"),
                      t_start=r.get("t_start"), t_end=r.get("t_end"),
                      t_start_rel=round(r["t_start"] - t0, 6) if t0 and r.get("t_start") else None,
                      duration=r.get("duration"), data=r.get("data") or {}, **extra)

        status, error = "completed", ""
        summary: dict = {}
        try:
            self._set(exp_id, status="preparing", started_at=time.time())
            event("phase", phase="preparing", nodes=nodes)
            for n in nodes:
                self.exp_nodes[n] = (exp_id, log_dir)
            self.refresh_contexts()
            gws = sorted({self.ops.node(n)["gateway_id"] for n in nodes})
            offline = [g for g in gws if not self.hub.online(g)]
            if offline:
                raise RuntimeError(f"gateway(s) {offline} offline")
            summary["gateways"] = {}
            for g in gws:
                try:
                    info = await self.hub.call(g, "sysinfo", None, {}, timeout=20)
                    summary["gateways"][g] = info.get("data", {})
                except Exception as e:  # informational only
                    summary["gateways"][g] = {"error": str(e)}

            active = list(nodes)
            if spec["firmware"]:
                assignments = {int(n): f for n, f in spec["firmware"].items()}
                dep_opts = {"verify": opts["verify"], "erase_all": opts["erase_all"],
                            "reset": opts["start_mode"] == "none"}
                dep_id = self.ops.new_deployment(exp["user_id"], assignments, dep_opts, exp_id)
                event("phase", phase="flashing", deployment=dep_id)
                res = await self.ops.deploy(dep_id, assignments, dep_opts, exp["user_id"], exp_id)
                record_results("flash", res)
                failed = [n for n, r in res.items() if not r.get("ok")]
                summary["flash"] = {"ok": len(res) - len(failed), "failed": failed,
                                    "deployment": dep_id}
                if failed and opts["require_all"]:
                    raise RuntimeError(f"flashing failed on node(s) {failed}")
                active = [n for n in nodes if n not in failed]
            if cancel.is_set():
                raise asyncio.CancelledError
            # Synchronised start: one t0 for all nodes
            t0 = time.time()
            self._set(exp_id, status="running", t0=t0)
            event("phase", phase="running", t0=t0, start_mode=opts["start_mode"], active=active)
            if opts["start_mode"] != "none":
                res = await self.ops.run_many(active, opts["start_mode"], user_id=exp["user_id"],
                                              experiment_id=exp_id)
                record_results("start", res)
            pending: list[asyncio.Future] = []
            for ev in spec["timeline"]:
                delay = t0 + ev["at"] - time.time()
                if delay > 0:
                    try:
                        await asyncio.wait_for(cancel.wait(), timeout=delay)
                    except asyncio.TimeoutError:
                        pass
                if cancel.is_set():
                    break
                pending.append(asyncio.ensure_future(self._timeline_event(ev, event, record_results,
                                                                          exp)))
            remaining = t0 + spec["duration"] - time.time()
            if remaining > 0 and not cancel.is_set():
                try:
                    await asyncio.wait_for(cancel.wait(), timeout=remaining)
                except asyncio.TimeoutError:
                    pass
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            if cancel.is_set():
                status = "cancelled"
        except asyncio.CancelledError:
            status = "cancelled"
        except Exception as e:
            log.exception("experiment %s failed", exp_id)
            status, error = "failed", str(e)
            event("error", message=str(e))
        finally:
            try:
                self._set(exp_id, status="stopping")
                event("phase", phase="stopping", stop_action=opts["stop_action"], status=status)
                if opts["stop_action"] != "none":
                    res = await self.ops.run_many(nodes, opts["stop_action"], user_id=exp["user_id"],
                                                  experiment_id=exp_id)
                    record_results("stop", res)
            except Exception as e:  # never leave the experiment hanging
                log.exception("stop action failed")
                event("error", message=f"stop action failed: {e}")
            for n in nodes:
                if self.exp_nodes.get(n, (None,))[0] == exp_id:
                    del self.exp_nodes[n]
            self._finish_reservation(exp)
            self.refresh_contexts()
            event("phase", phase="finished", status=status)
            evf.close()
            summary["log_lines"] = {str(n): self.logs.counts.get(("experiment", exp_id, n), 0)
                                    for n in nodes}
            self._set(exp_id, status=status, ended_at=time.time(), error=error,
                      result_json=json.dumps(summary))
            try:
                self.write_manifest(exp_id)
            except Exception:
                log.exception("manifest failed")
            self.tasks.pop(exp_id, None)
            self.cancel_flags.pop(exp_id, None)
            self.db.event("experiment", f"experiment {exp_id} {status}", user_id=exp["user_id"],
                          experiment_id=exp_id)

    async def _timeline_event(self, ev: dict, event, record_results, exp: dict) -> None:
        action = ev["action"]
        event("timeline", index=ev["index"], action=action, planned_at=ev["at"],
              nodes=ev.get("nodes"), args=ev.get("args"), origin=ev.get("origin"))
        if action == "mark":
            return
        res = await self.ops.run_many(ev["nodes"], action, ev.get("args") or {},
                                      user_id=exp["user_id"], experiment_id=exp["id"])
        record_results("result", res, index=ev["index"], planned_at=ev["at"])

    # -- archive -------------------------------------------------------------------------------
    def write_manifest(self, exp_id: int) -> str:
        exp = self.db.one("SELECT * FROM experiments WHERE id=?", exp_id)
        spec = json.loads(exp["spec_json"])
        user = self.db.one("SELECT id, username, full_name FROM users WHERE id=?", exp["user_id"])
        nodes = self.db.q(f"SELECT id, gateway_id, probe_serial, board, eui64, label, x, y, z "
                          f"FROM nodes WHERE id IN ({','.join('?' * len(spec['nodes']))})",
                          *spec["nodes"])
        fw_ids = sorted(set(spec["firmware"].values()) | {
            int(e["args"]["firmware_id"]) for e in spec["timeline"] if e["action"] == "flash"})
        fws = [self._fw_public(f) for f in (self.db.one("SELECT * FROM firmware WHERE id=?", i)
                                              for i in fw_ids) if f]
        manifest = {
            "format": "tischlab-bundle/1",
            "testbed_version": __version__,
            "experiment": {k: exp[k] for k in ("id", "name", "description", "status", "created_at",
                                                "scheduled_start", "started_at", "t0", "ended_at",
                                                "error", "parent_id")},
            "owner": user,
            "spec": spec,
            "result": json.loads(exp["result_json"] or "{}"),
            "nodes": nodes,
            "firmware": fws,
            "time_reference": "All timestamps are UNIX epoch seconds (UTC). Log lines carry the "
                              "gateway receive time; events carry the central node time. Both "
                              "clocks are disciplined by chrony (see result.gateways).",
            "generated_at": time.time(),
        }
        p = os.path.join(self.exp_dir(exp_id), "manifest.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump(manifest, f, indent=2)
        return p

    @staticmethod
    def _fw_public(f: dict) -> dict:
        return {"id": f["id"], "name": f["name"], "filename": f["filename"], "sha256": f["sha256"],
                "size": f["size"], "format": f["format"], "family": f["family"],
                "description": f["description"], "meta": json.loads(f["meta_json"] or "{}")}

    def bundle(self, exp_id: int) -> str:
        d = self.exp_dir(exp_id)
        exp = self.db.one("SELECT * FROM experiments WHERE id=?", exp_id)
        if exp["status"] in ACTIVE or exp["status"] == "scheduled":
            raise SpecError("the bundle is available once the experiment has finished")
        self.write_manifest(exp_id)
        spec = json.loads(exp["spec_json"])
        fw_dir = os.path.join(d, "firmware")
        os.makedirs(fw_dir, exist_ok=True)
        for f in json.load(open(os.path.join(d, "manifest.json")))["firmware"]:
            src = os.path.join(self.settings.dir("firmware"), f["sha256"])
            dst = os.path.join(fw_dir, f"{f['sha256'][:12]}-{os.path.basename(f['filename'])}")
            if os.path.exists(src) and not os.path.exists(dst):
                shutil.copyfile(src, dst)
        with open(os.path.join(d, "spec.json"), "w") as f:
            json.dump({k: spec[k] for k in ("name", "description", "nodes", "duration", "firmware",
                                             "options", "timeline")}, f, indent=2)
        sums = []
        for root, _, files in os.walk(d):
            for fn in sorted(files):
                if fn in ("SHA256SUMS", "bundle.zip"):
                    continue
                p = os.path.join(root, fn)
                h = hashlib.sha256(open(p, "rb").read()).hexdigest()
                sums.append(f"{h}  {os.path.relpath(p, d)}")
        with open(os.path.join(d, "SHA256SUMS"), "w") as f:
            f.write("\n".join(sorted(sums, key=lambda s: s[66:])) + "\n")
        with open(os.path.join(d, "README.txt"), "w") as f:
            f.write(README.format(id=exp_id, name=exp["name"]))
        zpath = os.path.join(d, "bundle.zip")
        tmp = zpath + ".tmp"
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as z:
            for root, _, files in os.walk(d):
                for fn in sorted(files):
                    if fn in ("bundle.zip", "bundle.zip.tmp"):
                        continue
                    p = os.path.join(root, fn)
                    z.write(p, os.path.join(f"experiment-{exp_id:05d}", os.path.relpath(p, d)))
        os.replace(tmp, zpath)
        return zpath


README = """TiSCHLab experiment bundle #{id}: {name}

manifest.json   experiment record, node inventory, firmware hashes, gateway/tool versions
spec.json       the normalized specification (re-submit it to repeat the experiment)
events.jsonl    one JSON object per line: phases, flash/start/stop results, timeline
                actions with planned and actual times (ground truth for failure analysis)
logs/node-NNN.log   serial output, one line per record: <unix_ts>\\t<text>
firmware/       the exact images that were flashed (file name starts with the SHA-256)
SHA256SUMS      checksums of every file (verify with: sha256sum -c SHA256SUMS)

Analyse with: python3 analysis/analyze.py <bundle.zip or directory>
"""
