#!/usr/bin/env python3
"""Analyse a TiSCHLab experiment bundle produced with the tb-6tisch-collect firmware.

    python3 analysis/analyze.py experiment-00012.zip [--out results/] [--slot-ms 10]

Outputs (in --out, default <bundle>-analysis/):
  summary.json     network-level metrics and per-node table
  nodes.csv        per node: sent, received, PDR, latency stats, hops, join time,
                   radio duty cycle
  packets.csv      one row per transmitted packet: node, seq, t_tx, t_rx, latency, hops
  pdr_timeline.csv PDR per time window (default 10 s) - shows failure/recovery effects
  recovery.csv     per injected failure: node, fail/recover times, time to first
                   successful transmission after recovery
  *.png            plots when matplotlib is installed

Only the Python standard library is required.
"""
from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import statistics
import sys
import zipfile
from collections import defaultdict

REC = re.compile(r"TB:(?P<type>[A-Z]+)\s*(?P<kv>.*)$")
KV = re.compile(r'(\w+)=("[^"]*"|\S+)')
FAIL_ACTIONS = {"power_off": "power_on", "halt": "resume", "reset_hold": "reset_release"}


class Bundle:
    def __init__(self, path: str):
        self.files: dict[str, bytes] = {}
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as z:
                for n in z.namelist():
                    if not n.endswith("/"):
                        self.files[n.split("/", 1)[1] if "/" in n else n] = z.read(n)
        else:
            for root, _, fs in os.walk(path):
                for fn in fs:
                    p = os.path.join(root, fn)
                    self.files[os.path.relpath(p, path)] = open(p, "rb").read()
        self.manifest = json.loads(self.files["manifest.json"])
        self.events = [json.loads(l) for l in self.files.get("events.jsonl", b"").decode().splitlines()
                       if l.strip()]

    def node_logs(self):
        for name, data in sorted(self.files.items()):
            m = re.match(r"logs/node-(\d+)\.log$", name)
            if m:
                yield int(m.group(1)), data.decode("utf-8", "replace").splitlines()


def parse_records(lines):
    for line in lines:
        ts_s, _, text = line.partition("\t")
        m = REC.search(text)
        if not m:
            continue
        try:
            ts = float(ts_s)
        except ValueError:
            continue
        kv = {k: v.strip('"') for k, v in KV.findall(m.group("kv"))}
        yield ts, m.group("type"), kv


def pct(values, q):
    if not values:
        return None
    s = sorted(values)
    k = (len(s) - 1) * q
    lo, hi = int(k), min(int(k) + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def u32_delta(a: int, b: int) -> int:
    return (b - a) % (1 << 32)


def analyse(bundle: Bundle, slot_ms: float, window: float, guard: float = 5.0) -> dict:
    """guard: packets sent in the last `guard` seconds of the experiment are left out of
    PDR and latency (they may still be in flight when the nodes are stopped)."""
    man = bundle.manifest
    t0 = man["experiment"].get("t0") or man["experiment"].get("started_at")
    t_end = man["experiment"].get("ended_at")
    cutoff = (t0 + float(man["spec"]["duration"]) - guard) if t0 else None
    fwid_to_node: dict[int, int] = {}
    tx: dict[int, dict[int, float]] = defaultdict(dict)   # node -> seq -> t_tx
    rx: dict[tuple, dict] = {}                              # (node, seq) -> info
    stats: dict[int, list] = defaultdict(list)
    roots: set[int] = set()
    first_assoc: dict[int, float] = {}
    for node, lines in bundle.node_logs():
        for ts, typ, kv in parse_records(lines):
            if typ == "BOOT" and kv.get("id", "").isdigit():
                fwid_to_node[int(kv["id"])] = node
            elif typ == "ROOT":
                roots.add(node)
            elif typ == "TX" and kv.get("seq", "").isdigit():
                tx[node].setdefault(int(kv["seq"]), ts)
            elif typ == "STAT":
                stats[node].append((ts, kv))
                if kv.get("assoc") == "1" and node not in first_assoc:
                    first_assoc[node] = ts
    for node, lines in bundle.node_logs():
        if node not in roots:
            continue
        for ts, typ, kv in parse_records(lines):
            if typ != "RX":
                continue
            try:
                src = fwid_to_node.get(int(kv["src"]), -int(kv["src"]))
                seq = int(kv["seq"])
            except (KeyError, ValueError):
                continue
            rx.setdefault((src, seq), {"t_rx": ts, "lat_slots": int(kv.get("lat_slots", 0)),
                                       "hops": int(kv.get("hops", 0))})

    nodes = sorted(set(tx) | {n for n, _ in bundle.node_logs()})
    per_node, packets = [], []
    all_lat = []
    for n in nodes:
        sent = {s_: t for s_, t in tx.get(n, {}).items() if cutoff is None or t <= cutoff}
        got = [(s, rx[(n, s)]) for s in sent if (n, s) in rx]
        lat = [r["lat_slots"] * slot_ms for _, r in got]
        all_lat += lat
        hops = [r["hops"] for _, r in got]
        duty = None
        st = stats.get(n, [])
        if len(st) >= 2:
            try:
                a, b = st[0][1], st[-1][1]
                d_total = u32_delta(int(a["total"]), int(b["total"]))
                d_radio = u32_delta(int(a["rx"]), int(b["rx"])) + u32_delta(int(a["tx"]), int(b["tx"]))
                duty = round(100.0 * d_radio / d_total, 3) if d_total else None
            except (KeyError, ValueError):
                duty = None
        first_tx = min(sent.values()) if sent else None
        per_node.append({
            "node": n, "role": "root" if n in roots else "node", "sent": len(sent),
            "received": len(got), "pdr": round(len(got) / len(sent), 4) if sent else None,
            "lat_mean_ms": round(statistics.mean(lat), 2) if lat else None,
            "lat_median_ms": round(statistics.median(lat), 2) if lat else None,
            "lat_p95_ms": round(pct(lat, 0.95), 2) if lat else None,
            "hops_mean": round(statistics.mean(hops), 2) if hops else None,
            "first_tx_s": round(first_tx - t0, 3) if (first_tx and t0) else None,
            "first_assoc_s": round(first_assoc[n] - t0, 3) if (n in first_assoc and t0) else None,
            "radio_duty_cycle_pct": duty})
        for s, t in sorted(sent.items()):
            r = rx.get((n, s))
            packets.append({"node": n, "seq": s, "t_tx": round(t - t0, 6) if t0 else t,
                            "t_rx": round(r["t_rx"] - t0, 6) if (r and t0) else None,
                            "latency_ms": r["lat_slots"] * slot_ms if r else None,
                            "hops": r["hops"] if r else None})

    # PDR over time
    timeline = []
    if packets and t0:
        horizon = max(p["t_tx"] for p in packets)
        k = 0
        while k * window <= horizon:
            win = [p for p in packets if k * window <= p["t_tx"] < (k + 1) * window]
            ok = sum(1 for p in win if p["t_rx"] is not None)
            timeline.append({"t_start": k * window, "t_end": (k + 1) * window, "sent": len(win),
                             "received": ok, "pdr": round(ok / len(win), 4) if win else None})
            k += 1

    # Failure injection ground truth -> recovery time
    recovery = []
    results = [e for e in bundle.events if e.get("kind") == "result" and e.get("ok")]
    for e in results:
        if e.get("action") not in FAIL_ACTIONS:
            continue
        n = e["node"]
        rec_action = FAIL_ACTIONS[e["action"]]
        rec = next((r for r in results if r.get("node") == n and r.get("action") == rec_action
                    and r.get("t_end", 0) >= e.get("t_end", 0)), None)
        t_fail = e.get("t_end")
        t_rec = rec.get("t_end") if rec else None
        first_ok = None
        if t_rec:
            later = sorted(t for s, t in tx.get(n, {}).items() if t >= t_rec and (n, s) in rx)
            first_ok = later[0] if later else None
        recovery.append({
            "node": n, "failure": e["action"], "t_fail": round(t_fail - t0, 3) if t0 else t_fail,
            "recovery_action": rec_action if rec else None,
            "t_recover": round(t_rec - t0, 3) if (t_rec and t0) else None,
            "time_to_first_delivered_s": round(first_ok - t_rec, 3) if (first_ok and t_rec) else None})

    senders = [p for p in per_node if p["role"] != "root" and p["sent"]]
    tot_sent = sum(p["sent"] for p in senders)
    tot_rx = sum(p["received"] for p in senders)
    return {
        "experiment": man["experiment"], "slot_ms": slot_ms, "guard_s": guard,
        "duration_s": round(t_end - t0, 3) if (t0 and t_end) else None,
        "roots": sorted(roots), "nodes": len(per_node),
        "network": {"sent": tot_sent, "received": tot_rx,
                    "pdr": round(tot_rx / tot_sent, 4) if tot_sent else None,
                    "lat_mean_ms": round(statistics.mean(all_lat), 2) if all_lat else None,
                    "lat_median_ms": round(statistics.median(all_lat), 2) if all_lat else None,
                    "lat_p95_ms": round(pct(all_lat, 0.95), 2) if all_lat else None},
        "per_node": per_node, "pdr_timeline": timeline, "recovery": recovery,
        "_packets": packets,
    }


def write_csv(path: str, rows: list[dict]) -> None:
    if not rows:
        return
    with open(path, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)


def plots(res: dict, out: str) -> list[str]:
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        return []
    made = []
    tl = [r for r in res["pdr_timeline"] if r["pdr"] is not None]
    if tl:
        fig, ax = plt.subplots(figsize=(7, 3))
        ax.step([r["t_start"] for r in tl], [100 * r["pdr"] for r in tl], where="post")
        for r in res["recovery"]:
            ax.axvline(r["t_fail"], color="tab:red", lw=0.8, ls="--")
            if r["t_recover"] is not None:
                ax.axvline(r["t_recover"], color="tab:green", lw=0.8, ls="--")
        ax.set_xlabel("time since t0 (s)")
        ax.set_ylabel("PDR (%)")
        ax.set_ylim(0, 105)
        ax.set_title("Packet delivery ratio (red: failure injected, green: recovery)")
        fig.tight_layout()
        p = os.path.join(out, "pdr_timeline.png")
        fig.savefig(p, dpi=150)
        made.append(p)
    lat = sorted(p["latency_ms"] for p in res["_packets"] if p["latency_ms"] is not None)
    if lat:
        fig, ax = plt.subplots(figsize=(5, 3))
        ax.plot(lat, [(i + 1) / len(lat) for i in range(len(lat))])
        ax.set_xlabel("end-to-end latency (ms)")
        ax.set_ylabel("CDF")
        fig.tight_layout()
        p = os.path.join(out, "latency_cdf.png")
        fig.savefig(p, dpi=150)
        made.append(p)
    return made


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("bundle")
    ap.add_argument("--out")
    ap.add_argument("--slot-ms", type=float, default=10.0,
                    help="TSCH timeslot length used to convert lat_slots (default 10 ms)")
    ap.add_argument("--window", type=float, default=10.0, help="PDR timeline window (s)")
    ap.add_argument("--guard", type=float, default=5.0,
                    help="ignore packets sent in the last GUARD seconds (in flight at stop)")
    a = ap.parse_args()
    res = analyse(Bundle(a.bundle), a.slot_ms, a.window, a.guard)
    out = a.out or (a.bundle.rstrip("/").removesuffix(".zip") + "-analysis")
    os.makedirs(out, exist_ok=True)
    packets = res.pop("_packets")
    write_csv(os.path.join(out, "nodes.csv"), res["per_node"])
    write_csv(os.path.join(out, "packets.csv"), packets)
    write_csv(os.path.join(out, "pdr_timeline.csv"), res["pdr_timeline"])
    write_csv(os.path.join(out, "recovery.csv"), res["recovery"])
    res["_packets"] = packets
    made = plots(res, out)
    res.pop("_packets")
    with open(os.path.join(out, "summary.json"), "w") as f:
        json.dump(res, f, indent=2)
    net = res["network"]
    print(f"experiment #{res['experiment']['id']} {res['experiment']['name']}: "
          f"{res['nodes']} nodes, roots {res['roots']}")
    print(f"network PDR {net['pdr']}  sent {net['sent']}  received {net['received']}  "
          f"latency mean/median/p95 {net['lat_mean_ms']}/{net['lat_median_ms']}/{net['lat_p95_ms']} ms")
    for r in res["recovery"]:
        print(f"  node {r['node']}: {r['failure']} at {r['t_fail']} s, recovered at "
              f"{r['t_recover']} s, first delivered packet after {r['time_to_first_delivered_s']} s")
    print(f"results in {out}" + (f" (plots: {', '.join(os.path.basename(p) for p in made)})" if made else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
