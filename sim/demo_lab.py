#!/usr/bin/env python3
"""Run a complete TiSCHLab instance on one computer with emulated LaunchPads.

Starts the virtual lab (fake sysfs + pseudo-terminals), the central server and
one gateway agent per virtual gateway (using mock_openocd.py / mock_uhubctl.py),
registers the gateways and assigns node IDs 1..N. Use it to try the web UI, to
develop experiments and in the automated end-to-end tests.

    python3 sim/demo_lab.py --workdir /tmp/tischlab-demo --port 8080
    python3 sim/demo_lab.py --tls        # HTTPS/WSS with a throw-away certificate
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)


class Api:
    def __init__(self, base: str, cafile: str | None = None):
        self.base = base.rstrip("/")
        self.token = None
        self.ctx = ssl.create_default_context(cafile=cafile) if base.startswith("https") else None

    def req(self, method: str, path: str, body=None, raw: bytes | None = None,
            ctype: str = "application/json", expect=(200,)):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        r = urllib.request.Request(self.base + path, data=data, method=method)
        if data is not None:
            r.add_header("Content-Type", ctype)
        if self.token:
            r.add_header("Authorization", f"Bearer {self.token}")
        try:
            with urllib.request.urlopen(r, context=self.ctx, timeout=60) as resp:
                payload = resp.read()
                status = resp.status
        except urllib.error.HTTPError as e:
            payload, status = e.read(), e.code
        if status not in expect:
            raise RuntimeError(f"{method} {path} -> {status}: {payload[:300]!r}")
        try:
            return json.loads(payload) if payload else None
        except ValueError:
            return payload

    def login(self, user: str, password: str) -> None:
        self.token = self.req("POST", "/api/auth/login", {"username": user, "password": password})["token"]


def make_cert(d: str) -> tuple[str, str]:
    crt, key = os.path.join(d, "central.crt"), os.path.join(d, "central.key")
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "30",
                    "-subj", "/CN=localhost", "-keyout", key, "-out", crt,
                    "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1"],
                   check=True, capture_output=True)
    return crt, key


class DemoLab:
    def __init__(self, workdir: str, gateways: int = 8, nodes: int = 5, port: int = 8080,
                 tls: bool = False, cc26x2_gateways: int = 2, python: str = sys.executable,
                 admin_password: str = "admin-demo-pw", flash_delay: float = 1.0,
                 fail_serials: str = "", send_interval: float = 2.0):
        self.workdir, self.G, self.N, self.port, self.tls = workdir, gateways, nodes, port, tls
        self.cc26x2_gateways, self.python = cc26x2_gateways, python
        self.admin_password = admin_password
        self.flash_delay, self.fail_serials, self.send_interval = flash_delay, fail_serials, send_interval
        self.procs: dict[str, subprocess.Popen] = {}
        self.vlab = os.path.join(workdir, "vlab")
        self.cafile = None
        scheme = "https" if tls else "http"
        self.url = f"{scheme}://127.0.0.1:{port}"
        self.gw_cfg: dict[str, str] = {}

    def _spawn(self, name: str, args: list[str], env: dict | None = None) -> None:
        logf = open(os.path.join(self.workdir, f"{name}.log"), "ab")
        e = dict(os.environ, **(env or {}))
        self.procs[name] = subprocess.Popen(args, stdout=logf, stderr=subprocess.STDOUT, env=e,
                                            start_new_session=True)

    def start(self) -> "DemoLab":
        if os.path.exists(self.workdir):
            shutil.rmtree(self.workdir)
        os.makedirs(self.workdir)
        self._spawn("virtual_lab", [self.python, os.path.join(HERE, "virtual_lab.py"), "--root",
                                    self.vlab, "--gateways", str(self.G), "--nodes", str(self.N),
                                    "--send-interval", str(self.send_interval), "--stats-period", "5",
                                    "--scale", "0.5"])
        conf = os.path.join(self.workdir, "central.ini")
        lines = ["[server]", "host = 127.0.0.1", f"port = {self.port}",
                 f"data_dir = {os.path.join(self.workdir, 'central-data')}"]
        if self.tls:
            crt, key = make_cert(self.workdir)
            self.cafile = crt
            lines += [f"tls_cert = {crt}", f"tls_key = {key}"]
        lines += ["[policy]", "max_reservation_hours = 48", "release_action = none"]
        with open(conf, "w") as f:
            f.write("\n".join(lines) + "\n")
        self._spawn("central", [self.python, "-m", "tischlab_central"],
                    {"PYTHONPATH": os.path.join(REPO, "central"), "TISCHLAB_CONFIG": conf,
                     "TISCHLAB_ADMIN_PASSWORD": self.admin_password})
        api = Api(self.url, self.cafile)
        for _ in range(100):
            try:
                api.req("GET", "/api/system", expect=(401,))
                break
            except Exception:
                time.sleep(0.2)
        else:
            raise RuntimeError("central server did not start; see central.log")
        api.login("admin", self.admin_password)
        self.api = api
        for g in range(1, self.G + 1):
            gid = f"gw{g:02d}"
            tok = api.req("POST", "/api/gateways", {"id": gid, "name": f"Gateway{g:02d}",
                                                    "location": f"virtual rack {g}"})["token"]
            cfg = os.path.join(self.workdir, f"{gid}.ini")
            gwroot = os.path.join(self.vlab, gid)
            with open(cfg, "w") as f:
                f.write("\n".join([
                    "[gateway]", f"id = {gid}", f"central_url = {self.url}", f"token = {tok}",
                    f"ca_file = {self.cafile or ''}",
                    f"cache_dir = {os.path.join(self.workdir, gid, 'cache')}",
                    f"log_dir = {os.path.join(self.workdir, gid, 'serial')}",
                    "max_parallel_ops = 5", "[hardware]",
                    f"openocd = {os.path.join(HERE, 'mock_openocd.py')}",
                    f"uhubctl = {os.path.join(HERE, 'mock_uhubctl.py')}",
                    f"sysfs_root = {os.path.join(gwroot, 'sys')}",
                    f"dev_root = {os.path.join(gwroot, 'dev')}", "scan_interval = 0.5", ""]))
            self.gw_cfg[gid] = cfg
            self.start_gateway(gid)
        return self

    def start_gateway(self, gid: str) -> None:
        self._spawn(gid, [self.python, "-m", "tischlab_gateway", self.gw_cfg[gid]],
                    {"PYTHONPATH": os.path.join(REPO, "gateway"), "TISCHLAB_VLAB": self.vlab,
                     "MOCK_OPENOCD_DELAY": str(self.flash_delay),
                     "MOCK_FAIL_SERIALS": self.fail_serials})

    def stop_gateway(self, gid: str) -> None:
        p = self.procs.pop(gid, None)
        if p:
            os.killpg(p.pid, signal.SIGTERM)
            p.wait(10)

    def assign_nodes(self, timeout: float = 30) -> list[dict]:
        want = self.G * self.N
        t0 = time.time()
        while time.time() - t0 < timeout:
            probes = self.api.req("GET", "/api/probes")["unassigned"]
            if len(probes) >= want:
                break
            time.sleep(0.5)
        else:
            raise RuntimeError(f"only {len(probes)} of {want} probes discovered")
        probes.sort(key=lambda p: (p["gateway"], p["hub_port"]))
        out = []
        for i, p in enumerate(probes, 1):
            g = int(p["gateway"][2:])
            board = "cc26x2r1-launchpad" if g > self.G - self.cc26x2_gateways else "cc2650-launchpad"
            out.append(self.api.req("POST", "/api/nodes", {
                "id": i, "gateway_id": p["gateway"], "probe_serial": p["serial"], "board": board,
                "label": f"{p['gateway']}-p{p['hub_port']}", "x": float(g), "y": float(p["hub_port"]),
                "z": 0.0}))
        return out

    def stop(self) -> None:
        for name, p in list(self.procs.items()):
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        for p in self.procs.values():
            try:
                p.wait(10)
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, signal.SIGKILL)
        self.procs.clear()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--workdir", default="/tmp/tischlab-demo")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--gateways", type=int, default=8)
    ap.add_argument("--nodes", type=int, default=5)
    ap.add_argument("--tls", action="store_true")
    ap.add_argument("--admin-password", default="admin-demo-pw")
    a = ap.parse_args()
    lab = DemoLab(a.workdir, a.gateways, a.nodes, a.port, a.tls, admin_password=a.admin_password)
    try:
        lab.start()
        lab.assign_nodes()
        print(f"TiSCHLab demo running at {lab.url}  (user admin / {a.admin_password})")
        print(f"logs: {a.workdir}/*.log  - press Ctrl-C to stop", flush=True)
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        lab.stop()


if __name__ == "__main__":
    main()
