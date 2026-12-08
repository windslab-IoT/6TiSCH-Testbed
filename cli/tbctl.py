#!/usr/bin/env python3
"""tbctl - command-line client for the TiSCHLab REST API (Python standard library only).

Configure once (API tokens are created in the web UI under Account):
    tbctl config --url https://central.lab:8443 --token tla_... [--ca-file central.crt]

Examples:
    tbctl nodes
    tbctl reserve --nodes 1-20 --minutes 120 --purpose "TSCH baseline"
    tbctl firmware upload build/node.cc26x0-cc13x0 --name tb-node-cc2650 --meta node.json
    tbctl flash --nodes 1-20 --firmware 7
    tbctl action reset --nodes 3,4
    tbctl action serial_write --nodes 1 --line "rpl-set-root 1"
    tbctl submit experiment.json --wait --download
    tbctl logs 5 -n 50
"""
from __future__ import annotations

import argparse
import json
import mimetypes
import os
import ssl
import sys
import time
import urllib.error
import urllib.request
import uuid

CONF = os.path.expanduser("~/.config/tischlab/cli.json")


def node_list(spec: str) -> list[int]:
    out: list[int] = []
    for part in spec.split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-", 1)
            out += range(int(a), int(b) + 1)
        elif part:
            out.append(int(part))
    return sorted(set(out))


class Client:
    def __init__(self, url: str, token: str, ca_file: str = "", insecure: bool = False):
        self.url, self.token = url.rstrip("/"), token
        self.ctx = None
        if self.url.startswith("https"):
            self.ctx = ssl.create_default_context(cafile=ca_file or None)
            if insecure:
                self.ctx.check_hostname = False
                self.ctx.verify_mode = ssl.CERT_NONE

    def call(self, method: str, path: str, body=None, data: bytes | None = None,
             ctype: str | None = None, raw: bool = False):
        if body is not None:
            data, ctype = json.dumps(body).encode(), "application/json"
        req = urllib.request.Request(self.url + path, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self.token}")
        if ctype:
            req.add_header("Content-Type", ctype)
        try:
            with urllib.request.urlopen(req, context=self.ctx, timeout=300) as r:
                payload = r.read()
        except urllib.error.HTTPError as e:
            msg = e.read().decode(errors="replace")
            try:
                msg = json.loads(msg).get("detail", msg)
            except ValueError:
                pass
            sys.exit(f"error: {method} {path}: HTTP {e.code}: {msg}")
        except urllib.error.URLError as e:
            sys.exit(f"error: cannot reach {self.url}: {e.reason}")
        return payload if raw else (json.loads(payload) if payload else None)

    def upload(self, path: str, fields: dict) -> dict:
        boundary = uuid.uuid4().hex
        parts = []
        for k, v in fields.items():
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
        ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
        parts.append((f'--{boundary}\r\nContent-Disposition: form-data; name="file"; '
                      f'filename="{os.path.basename(path)}"\r\nContent-Type: {ctype}\r\n\r\n').encode())
        parts.append(open(path, "rb").read())
        parts.append(f"\r\n--{boundary}--\r\n".encode())
        return self.call("POST", "/api/firmware", data=b"".join(parts),
                         ctype=f"multipart/form-data; boundary={boundary}")


def table(rows: list[dict], cols: list[str]) -> None:
    if not rows:
        print("(none)")
        return
    w = {c: max(len(c), *(len(str(r.get(c, ""))) for r in rows)) for c in cols}
    print("  ".join(c.ljust(w[c]) for c in cols))
    for r in rows:
        print("  ".join(str(r.get(c, "")).ljust(w[c]) for c in cols))


def ts(t) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) if t else "-"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", default=os.environ.get("TISCHLAB_URL"))
    ap.add_argument("--token", default=os.environ.get("TISCHLAB_TOKEN"))
    ap.add_argument("--ca-file", default=os.environ.get("TISCHLAB_CA_FILE", ""))
    ap.add_argument("--insecure", action="store_true", help="skip TLS verification (testing only)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("config", help="store URL/token in ~/.config/tischlab/cli.json")
    sub.add_parser("nodes", help="list nodes and their state")
    fw = sub.add_parser("firmware", help="list or upload firmware")
    fw.add_argument("op", choices=["list", "upload"])
    fw.add_argument("file", nargs="?")
    fw.add_argument("--name", default="")
    fw.add_argument("--description", default="")
    fw.add_argument("--public", action="store_true")
    fw.add_argument("--meta", help="JSON file with build metadata (firmware/build.sh writes one)")
    r = sub.add_parser("reserve", help="reserve nodes")
    r.add_argument("--nodes", required=True)
    r.add_argument("--minutes", type=float, default=60)
    r.add_argument("--start", help="ISO 8601 start (default now)")
    r.add_argument("--purpose", default="")
    sub.add_parser("reservations", help="list current and future reservations")
    rel = sub.add_parser("release", help="end or cancel a reservation")
    rel.add_argument("id", type=int)
    fl = sub.add_parser("flash", help="flash firmware and wait for the result")
    fl.add_argument("--nodes", required=True)
    fl.add_argument("--firmware", type=int, required=True)
    fl.add_argument("--no-verify", action="store_true")
    fl.add_argument("--no-reset", action="store_true")
    fl.add_argument("--erase-all", action="store_true")
    ac = sub.add_parser("action", help="run a node action (reset, halt, power_off, ...)")
    ac.add_argument("action")
    ac.add_argument("--nodes", required=True)
    ac.add_argument("--line", help="text for serial_write")
    ac.add_argument("--firmware", type=int, help="firmware id for verify")
    sm = sub.add_parser("submit", help="submit an experiment specification (JSON)")
    sm.add_argument("spec")
    sm.add_argument("--wait", action="store_true")
    sm.add_argument("--download", action="store_true", help="download the bundle when finished")
    sub.add_parser("experiments", help="list experiments")
    st = sub.add_parser("status", help="show one experiment")
    st.add_argument("id", type=int)
    cn = sub.add_parser("cancel", help="cancel an experiment")
    cn.add_argument("id", type=int)
    dl = sub.add_parser("download", help="download an experiment bundle")
    dl.add_argument("id", type=int)
    dl.add_argument("-o", "--output")
    lg = sub.add_parser("logs", help="recent serial lines of a node")
    lg.add_argument("node", type=int)
    lg.add_argument("-n", type=int, default=100)
    a = ap.parse_args()

    conf = {}
    if os.path.exists(CONF):
        conf = json.load(open(CONF))
    if a.cmd == "config":
        conf.update({k: v for k, v in (("url", a.url), ("token", a.token), ("ca_file", a.ca_file)) if v})
        os.makedirs(os.path.dirname(CONF), exist_ok=True)
        with open(os.open(CONF, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(conf, f, indent=2)
        print(f"saved {CONF}")
        return
    url, token = a.url or conf.get("url"), a.token or conf.get("token")
    if not url or not token:
        sys.exit("set --url and --token (or run 'tbctl config')")
    cl = Client(url, token, a.ca_file or conf.get("ca_file", ""), a.insecure)

    if a.cmd == "nodes":
        rows = cl.call("GET", "/api/nodes")
        for n in rows:
            lv = n["live"]
            n["state"] = ("offline" if not lv.get("gateway_online") else
                          "absent" if not lv.get("present") else lv.get("busy") or lv.get("cpu", "?"))
            n["reserved"] = n.get("reserved_by") or ""
        table(rows, ["id", "gateway_id", "board", "eui64", "state", "fw_name", "reserved"])
    elif a.cmd == "firmware" and a.op == "list":
        table(cl.call("GET", "/api/firmware"), ["id", "name", "family", "format", "size", "owner", "sha256"])
    elif a.cmd == "firmware":
        if not a.file:
            sys.exit("give the image file")
        meta = open(a.meta).read() if a.meta else "{}"
        f = cl.upload(a.file, {"name": a.name, "description": a.description,
                               "public": "true" if a.public else "false", "meta": meta})
        print(f"uploaded firmware {f['id']}: {f['name']} ({f['family']}, {f['size']} bytes) "
              f"sha256 {f['sha256']}")
        for w in f.get("warnings", []):
            print(f"  warning: {w}")
    elif a.cmd == "reserve":
        body = {"nodes": node_list(a.nodes), "duration_minutes": a.minutes, "purpose": a.purpose}
        if a.start:
            body["start"] = a.start
        res = cl.call("POST", "/api/reservations", body)
        print(f"reservation {res['id']}: nodes {res['nodes']} {ts(res['start_ts'])} -> {ts(res['end_ts'])}")
    elif a.cmd == "reservations":
        rows = cl.call("GET", "/api/reservations")
        for x in rows:
            x["start"], x["end"] = ts(x["start_ts"]), ts(x["end_ts"])
        table(rows, ["id", "username", "status", "start", "end", "nodes", "purpose"])
    elif a.cmd == "release":
        print(cl.call("DELETE", f"/api/reservations/{a.id}"))
    elif a.cmd == "flash":
        nodes = node_list(a.nodes)
        dep = cl.call("POST", "/api/deployments", {
            "assignments": {str(n): a.firmware for n in nodes}, "verify": not a.no_verify,
            "reset": not a.no_reset, "erase_all": a.erase_all})
        print(f"deployment {dep['id']} started on {len(nodes)} node(s)")
        while True:
            d = cl.call("GET", f"/api/deployments/{dep['id']}")
            if d["status"] != "running":
                break
            time.sleep(1)
        for n, r in sorted(d["results"].items(), key=lambda kv: int(kv[0])):
            print(f"  node {n:>3}: {'ok' if r['ok'] else 'FAILED - ' + str(r['error'])} "
                  f"({r.get('duration', 0):.1f} s)")
        print(f"status: {d['status']}")
        sys.exit(0 if d["status"] == "completed" else 1)
    elif a.cmd == "action":
        args = {}
        if a.line is not None:
            args["line"] = a.line
        if a.firmware is not None:
            args["firmware_id"] = a.firmware
        res = cl.call("POST", "/api/nodes/actions", {"action": a.action, "nodes": node_list(a.nodes),
                                                     "args": args})
        bad = 0
        for r in res["results"]:
            bad += not r["ok"]
            print(f"  node {r['node']:>3}: {'ok' if r['ok'] else 'FAILED - ' + str(r['error'])} "
                  f"{json.dumps(r['data']) if r['data'] else ''}")
        sys.exit(1 if bad else 0)
    elif a.cmd == "submit":
        spec = json.load(open(a.spec))
        exp = cl.call("POST", "/api/experiments", spec)
        print(f"experiment {exp['id']} scheduled for {ts(exp['scheduled_start'])}")
        if a.wait or a.download:
            last = None
            while True:
                e = cl.call("GET", f"/api/experiments/{exp['id']}")
                if e["status"] != last:
                    print(f"  {time.strftime('%H:%M:%S')} {e['status']}")
                    last = e["status"]
                if e["status"] in ("completed", "failed", "cancelled"):
                    break
                time.sleep(2)
            if e.get("error"):
                print(f"  error: {e['error']}")
            if a.download:
                out = f"tischlab-experiment-{exp['id']:05d}.zip"
                open(out, "wb").write(cl.call("GET", f"/api/experiments/{exp['id']}/bundle.zip", raw=True))
                print(f"bundle saved to {out}")
    elif a.cmd == "experiments":
        rows = cl.call("GET", "/api/experiments")
        for x in rows:
            x["start"] = ts(x["scheduled_start"])
            x["nodes"] = len(x["spec"]["nodes"])
        table(rows, ["id", "name", "status", "start", "nodes", "username"])
    elif a.cmd == "status":
        print(json.dumps(cl.call("GET", f"/api/experiments/{a.id}"), indent=2))
    elif a.cmd == "cancel":
        print(cl.call("POST", f"/api/experiments/{a.id}/cancel"))
    elif a.cmd == "download":
        out = a.output or f"tischlab-experiment-{a.id:05d}.zip"
        open(out, "wb").write(cl.call("GET", f"/api/experiments/{a.id}/bundle.zip", raw=True))
        print(f"saved {out}")
    elif a.cmd == "logs":
        for t, text in cl.call("GET", f"/api/nodes/{a.node}/logs?n={a.n}"):
            print(f"{time.strftime('%H:%M:%S', time.localtime(t))}.{int(t % 1 * 1000):03d}  {text}")


if __name__ == "__main__":
    main()
