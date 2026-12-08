"""TiSCHLab gateway agent: connects to the central node over a WebSocket and
executes node commands with OpenOCD, uhubctl and pyserial."""
from __future__ import annotations

import asyncio
import configparser
import hashlib
import json
import logging
import os
import platform
import random
import socket
import ssl
import subprocess
import sys
import time
from collections import deque

import aiohttp

from . import __version__
from .hardware import BOARD_PROFILES, OpenOCD, PowerSwitch, ProbeScanner
from .serialio import RotatingLog, SerialReader

log = logging.getLogger("tischlab.gateway")
EXT = {"elf": ".elf", "ihex": ".hex", "bin": ".bin"}


class Config:
    def __init__(self, path: str):
        cp = configparser.ConfigParser()
        if not cp.read(path):
            raise SystemExit(f"cannot read {path}")
        g = cp["gateway"]
        self.id = g["id"]
        self.central = g["central_url"].rstrip("/")
        self.token = g["token"]
        self.ca_file = g.get("ca_file", "")
        self.tls_verify = g.getboolean("tls_verify", True)
        self.cache_dir = g.get("cache_dir", "/var/cache/tischlab")
        self.log_dir = g.get("log_dir", "/var/log/tischlab/serial")
        self.max_parallel = g.getint("max_parallel_ops", 5)
        h = cp["hardware"] if cp.has_section("hardware") else {}
        self.openocd = h.get("openocd", "openocd")
        self.openocd_scripts = h.get("openocd_scripts", "")
        self.adapter_speed = int(h.get("adapter_speed", "0")) or None
        self.reset_method = h.get("reset_method", "vectreset")
        self.uhubctl = h.get("uhubctl", "uhubctl")
        self.uhubctl_sudo = str(h.get("uhubctl_sudo", "false")).lower() == "true"
        self.uhubctl_repeat = int(h.get("uhubctl_repeat", "1"))
        self.sysfs_root = h.get("sysfs_root", "/sys")
        self.dev_root = h.get("dev_root", "/dev")
        self.baudrate = int(h.get("baudrate", "115200"))
        self.scan_interval = float(h.get("scan_interval", "1.0"))
        if self.reset_method not in ("vectreset", "sysreset"):
            raise SystemExit("hardware.reset_method must be vectreset or sysreset")


class Agent:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.scanner = ProbeScanner(cfg.sysfs_root, cfg.dev_root)
        self.openocd = OpenOCD(cfg.openocd, cfg.adapter_speed, cfg.reset_method,
                               cfg.openocd_scripts)
        self.power = PowerSwitch(cfg.uhubctl, cfg.uhubctl_sudo, cfg.uhubctl_repeat)
        self.nodes: dict[int, dict] = {}       # node -> config from central
        self.by_serial: dict[str, int] = {}
        self.probes = {}                       # serial -> Probe
        self.readers: dict[int, SerialReader] = {}
        self.backups: dict[int, RotatingLog] = {}
        self.state: dict[int, dict] = {}
        self.locks: dict[int, asyncio.Lock] = {}
        self.sem = asyncio.Semaphore(cfg.max_parallel)
        self.fw_locks: dict[str, asyncio.Lock] = {}
        self.lines: deque = deque(maxlen=200_000)
        self.ws: aiohttp.ClientWebSocketResponse | None = None
        self.session: aiohttp.ClientSession | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.started = time.time()
        os.makedirs(os.path.join(cfg.cache_dir, "fw"), exist_ok=True)

    # ------------------------------------------------------------------ plumbing
    @property
    def ws_url(self) -> str:
        base = self.cfg.central.replace("https://", "wss://").replace("http://", "ws://")
        return base + "/api/gateway/ws"

    def ssl_ctx(self):
        if not self.cfg.central.startswith("https"):
            return None
        if not self.cfg.tls_verify:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            return ctx
        return ssl.create_default_context(cafile=self.cfg.ca_file or None)

    @property
    def headers(self) -> dict:
        return {"Authorization": f"Bearer {self.cfg.token}", "X-Gateway-Id": self.cfg.id}

    async def send(self, msg: dict) -> bool:
        ws = self.ws
        if ws is None or ws.closed:
            return False
        try:
            await ws.send_str(json.dumps(msg))
            return True
        except (ConnectionError, RuntimeError, aiohttp.ClientError):
            return False

    def set_state(self, node: int, **kw) -> None:
        st = self.state.setdefault(node, {"present": False, "tty": None, "serial_open": False,
                                          "power": "unknown", "cpu": "unknown", "busy": None,
                                          "error": None})
        changed = {k: v for k, v in kw.items() if st.get(k) != v}
        if changed:
            st.update(changed)
            if self.loop:
                asyncio.ensure_future(self.send({"type": "node_state", "node": node, "state": st}))

    # ------------------------------------------------------------------ serial
    def _on_lines(self, node: int, items: list) -> None:
        # called from reader threads
        self.loop.call_soon_threadsafe(self.lines.extend, items)

    def _on_serial_state(self, node: int, is_open: bool, err: str | None) -> None:
        self.loop.call_soon_threadsafe(lambda: self.set_state(node, serial_open=is_open))

    def _start_reader(self, node: int, tty: str) -> None:
        r = self.readers.get(node)
        if r and r.is_alive() and r.path == tty:
            return
        if r:
            r.stop()
        if node not in self.backups:
            self.backups[node] = RotatingLog(os.path.join(self.cfg.log_dir, f"node-{node:03d}.log"))
        r = SerialReader(node, tty, self.cfg.baudrate, self._on_lines, self._on_serial_state,
                         self.backups[node])
        self.readers[node] = r
        r.start()

    def _stop_reader(self, node: int) -> None:
        r = self.readers.pop(node, None)
        if r:
            r.stop()

    async def flush_lines(self) -> None:
        while True:
            await asyncio.sleep(0.1)
            while self.lines and self.ws is not None and not self.ws.closed:
                batch = [self.lines.popleft() for _ in range(min(len(self.lines), 2000))]
                if not await self.send({"type": "serial", "lines": batch}):
                    self.lines.extendleft(reversed(batch))
                    break

    # ------------------------------------------------------------------ discovery
    async def scan_loop(self) -> None:
        last_sent = None
        while True:
            try:
                probes = await asyncio.get_running_loop().run_in_executor(None, self.scanner.scan)
                self.probes = probes
                for node, nc in self.nodes.items():
                    p = probes.get(nc["serial"])
                    if p:
                        if self.state.get(node, {}).get("power") != "on":
                            self.set_state(node, power="on")
                        self.set_state(node, present=True, tty=p.tty)
                        if p.tty:
                            self._start_reader(node, p.tty)
                    else:
                        self.set_state(node, present=False, tty=None)
                snapshot = sorted((p.serial, p.usb_path, p.tty) for p in probes.values())
                if snapshot != last_sent:
                    if await self.send({"type": "probes",
                                        "probes": [p.as_dict() for p in probes.values()]}):
                        last_sent = snapshot
            except Exception:
                log.exception("probe scan failed")
            await asyncio.sleep(self.cfg.scan_interval)

    def apply_config(self, nodes: list[dict]) -> None:
        new = {int(n["node"]): n for n in nodes}
        for node in set(self.nodes) - set(new):
            self._stop_reader(node)
            self.state.pop(node, None)
        self.nodes = new
        self.by_serial = {n["serial"]: node for node, n in new.items()}
        log.info("configuration: %d node(s): %s", len(new), sorted(new))

    # ------------------------------------------------------------------ firmware
    async def fetch_firmware(self, args: dict) -> str:
        sha, fmt = args["sha256"], args["format"]
        path = os.path.join(self.cfg.cache_dir, "fw", sha + EXT.get(fmt, ".bin"))
        lock = self.fw_locks.setdefault(sha, asyncio.Lock())
        async with lock:
            if os.path.exists(path) and self._sha(path) == sha:
                return path
            url = self.cfg.central + args["url"]
            async with self.session.get(url, headers=self.headers, ssl=self.ssl_ctx()) as resp:
                if resp.status != 200:
                    raise RuntimeError(f"firmware download failed: HTTP {resp.status}")
                data = await resp.read()
            if hashlib.sha256(data).hexdigest() != sha:
                raise RuntimeError("firmware download corrupted (SHA-256 mismatch)")
            tmp = path + ".tmp"
            with open(tmp, "wb") as f:
                f.write(data)
            os.replace(tmp, path)
            return path

    @staticmethod
    def _sha(path: str) -> str:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 16), b""):
                h.update(chunk)
        return h.hexdigest()

    # ------------------------------------------------------------------ commands
    async def handle_cmd(self, msg: dict) -> None:
        rid, action, node, args = msg.get("id"), msg.get("action"), msg.get("node"), msg.get("args") or {}
        t0 = time.time()
        try:
            data = await self.execute(rid, action, node, args)
            result = {"type": "result", "id": rid, "ok": True, "data": data}
        except Exception as e:  # report every failure to the central node
            if not isinstance(e, (RuntimeError, ValueError, OSError)):
                log.exception("command %s failed", action)
            result = {"type": "result", "id": rid, "ok": False, "error": str(e) or repr(e)}
        result["duration"] = round(time.time() - t0, 3)
        if node is not None:
            self.set_state(node, error=None if result["ok"] else result.get("error"))
        await self.send(result)

    def progress(self, rid: str, node: int, stage: str, pct: int | None = None, msg: str = ""):
        asyncio.ensure_future(self.send({"type": "progress", "id": rid, "node": node,
                                         "stage": stage, "pct": pct, "msg": msg}))

    async def execute(self, rid: str, action: str, node: int | None, args: dict) -> dict:
        if action == "sysinfo":
            return await self.sysinfo()
        if node not in self.nodes:
            raise ValueError(f"node {node} is not configured on gateway {self.cfg.id}")
        nc = self.nodes[node]
        profile = BOARD_PROFILES.get(nc["board"])
        if profile is None:
            raise ValueError(f"no board profile for {nc['board']}")
        serial = nc["serial"]
        lock = self.locks.setdefault(node, asyncio.Lock())
        async with lock:
            self.set_state(node, busy=action)
            try:
                return await self._dispatch(rid, action, node, nc, profile, serial, args)
            finally:
                self.set_state(node, busy=None)

    def _need_probe(self, serial: str) -> None:
        if serial not in self.probes:
            raise RuntimeError("XDS110 probe not present on USB (unplugged or powered off)")

    async def _dispatch(self, rid, action, node, nc, profile, serial, args) -> dict:
        oo = self.openocd
        if action == "serial_write":
            r = self.readers.get(node)
            if not r:
                raise RuntimeError("serial port not open")
            await asyncio.get_running_loop().run_in_executor(None, r.write_line, args["line"])
            return {"written": len(args["line"]) + 1}

        if action in ("power_off", "power_on", "power_cycle"):
            if node in oo.holds:
                await oo.end_hold(node, release=False)
            p = self.probes.get(serial)
            loc = (p.hub_location if p else "") or args.get("hub_location") or nc.get("hub_location")
            port = (p.hub_port if p else None) or args.get("hub_port") or nc.get("hub_port")
            uh = {"power_off": "off", "power_on": "on", "power_cycle": "cycle"}[action]
            res = await self.power.set(loc, port, uh)
            if not res.ok:
                raise RuntimeError(res.error)
            want_present = action != "power_off"
            t0 = time.time()
            while time.time() - t0 < (20 if want_present else 8):
                await asyncio.sleep(0.25)
                if (serial in self.scanner.scan()) == want_present:
                    break
            self.probes = self.scanner.scan()
            seen = serial in self.probes
            self.set_state(node, present=seen, power="on" if want_present else "off",
                           cpu="unknown" if not want_present else "running")
            if not seen:
                self.set_state(node, tty=None, serial_open=False)
            if seen != want_present:
                raise RuntimeError(f"uhubctl reported success but the probe is "
                                   f"{'still visible' if seen else 'not back'} after "
                                   f"{time.time() - t0:.1f} s (hub may not cut VBUS)")
            return {"hub_location": loc, "hub_port": port, "settle_s": round(time.time() - t0, 2)}

        self._need_probe(serial)
        if action in ("resume", "reset_release"):
            sess = oo.holds.get(node)
            want = "halt" if action == "resume" else "reset_hold"
            if not sess or sess.kind != want:
                raise RuntimeError(f"node is not in a {want.replace('_', ' ')} state")
            res = await oo.end_hold(node, release=True)
            if not res.ok:
                raise RuntimeError(res.error)
            self.set_state(node, cpu="running")
            return {"output": res.output[-500:]}

        if node in oo.holds:  # any other operation ends a hold session first
            await oo.end_hold(node, release=False)

        async with self.sem:
            if action == "flash":
                self.progress(rid, node, "download", 5)
                path = await self.fetch_firmware(args)
                self.progress(rid, node, "programming", 20)

                def on_line(line: str) -> None:
                    if "Verify Started" in line:
                        self.progress(rid, node, "verifying", 70)
                    elif "Resetting Target" in line:
                        self.progress(rid, node, "resetting", 90)
                    elif "Programming Finished" in line:
                        self.progress(rid, node, "programmed", 60)

                res = await oo.program(serial, profile, path, args["format"],
                                       verify=args.get("verify", True), reset=args.get("reset", True),
                                       erase_all=args.get("erase_all", False), timeout=200,
                                       on_line=on_line)
                if not res.ok:
                    raise RuntimeError(res.error)
                self.progress(rid, node, "done", 100)
                self.set_state(node, cpu="running" if args.get("reset", True) else "halted")
                return {"sha256": args["sha256"], "verified": bool(args.get("verify", True)),
                        "openocd_s": round(res.duration, 2)}
            if action == "verify":
                path = await self.fetch_firmware(args)
                res = await oo.verify(serial, profile, path, args["format"], timeout=80)
                if not res.ok:
                    raise RuntimeError(res.error)
                return {"sha256": args["sha256"], "match": True, "openocd_s": round(res.duration, 2)}
            if action == "reset":
                res = await oo.reset(serial, profile, timeout=40)
                if not res.ok:
                    raise RuntimeError(res.error)
                self.set_state(node, cpu="running")
                return {"method": oo.reset_method, "openocd_s": round(res.duration, 2)}
            if action == "erase":
                res = await oo.erase(serial, profile, timeout=110)
                if not res.ok:
                    raise RuntimeError(res.error)
                self.set_state(node, cpu="erased")
                return {"openocd_s": round(res.duration, 2)}
            if action == "read_eui64":
                res, words = await oo.read_words(serial, profile, profile["eui64_addr"], 2, 40)
                if not res.ok:
                    raise RuntimeError(res.error)
                # Contiki-NG copies these 8 bytes in reverse order (ieee-addr.c)
                return {"eui64": f"{words[1]:08x}{words[0]:08x}"}
            if action in ("halt", "reset_hold"):
                res = await oo.start_hold(node, serial, profile, action)
                if not res.ok:
                    raise RuntimeError(res.error)
                self.set_state(node, cpu="halted" if action == "halt" else "reset")
                return {"session": action}
        raise ValueError(f"unknown action {action}")

    # ------------------------------------------------------------------ info
    async def sysinfo(self) -> dict:
        info = {"gateway": self.cfg.id, "agent_version": __version__, "hostname": socket.gethostname(),
                "kernel": platform.release(), "python": platform.python_version(),
                "openocd": self.openocd.version_str, "uhubctl": self.power.version(),
                "reset_method": self.cfg.reset_method, "uptime_s": round(time.time() - self.started),
                "time": time.time(), "probes": [p.as_dict() for p in self.probes.values()],
                "nodes": {str(k): v for k, v in self.state.items()}, "chrony": None}
        try:
            out = await asyncio.get_running_loop().run_in_executor(None, lambda: subprocess.run(
                ["chronyc", "-c", "tracking"], capture_output=True, text=True, timeout=5).stdout)
            f = out.strip().split(",")
            if len(f) >= 14:
                info["chrony"] = {"reference": f[1], "stratum": int(f[2]),
                                  "system_offset_s": float(f[4]), "last_offset_s": float(f[5]),
                                  "rms_offset_s": float(f[6]), "leap": f[13]}
        except (OSError, ValueError, subprocess.SubprocessError):
            info["chrony"] = "unavailable"
        return info

    async def hello(self) -> dict:
        return {"type": "hello", "gateway": self.cfg.id, "agent_version": __version__,
                "openocd": self.openocd.version_str, "uhubctl": self.power.version(),
                "kernel": platform.release(), "python": platform.python_version(),
                "hostname": socket.gethostname(), "reset_method": self.cfg.reset_method}

    # ------------------------------------------------------------------ main loop
    async def connection_loop(self) -> None:
        backoff = 1.0
        while True:
            try:
                async with self.session.ws_connect(self.ws_url, headers=self.headers,
                                                   ssl=self.ssl_ctx(), heartbeat=20,
                                                   max_msg_size=16 * 2 ** 20) as ws:
                    self.ws = ws
                    backoff = 1.0
                    log.info("connected to %s", self.ws_url)
                    await self.send(await self.hello())
                    await self.send({"type": "probes",
                                     "probes": [p.as_dict() for p in self.probes.values()]})
                    for node, st in self.state.items():
                        await self.send({"type": "node_state", "node": node, "state": st})
                    async for m in ws:
                        if m.type != aiohttp.WSMsgType.TEXT:
                            if m.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSE):
                                break
                            continue
                        msg = json.loads(m.data)
                        t = msg.get("type")
                        if t == "cmd":
                            asyncio.ensure_future(self.handle_cmd(msg))
                        elif t == "config":
                            self.apply_config(msg.get("nodes", []))
                        elif t == "ping":
                            await self.send({"type": "pong"})
                    log.warning("connection closed (code %s)", ws.close_code)
            except (aiohttp.ClientError, OSError, asyncio.TimeoutError) as e:
                log.warning("cannot reach central node: %s", e)
            finally:
                self.ws = None
            await asyncio.sleep(backoff + random.random())
            backoff = min(backoff * 2, 30)

    async def run(self) -> None:
        self.loop = asyncio.get_running_loop()
        timeout = aiohttp.ClientTimeout(total=None, connect=10, sock_read=None)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            self.session = session
            log.info("TiSCHLab gateway %s (agent %s, OpenOCD %s, '%s' selects probes)", self.cfg.id,
                     __version__, self.openocd.version_str, self.openocd.serial_cmd)
            await asyncio.gather(self.connection_loop(), self.scan_loop(), self.flush_lines())


def main(argv: list[str] | None = None) -> None:
    argv = argv if argv is not None else sys.argv[1:]
    path = argv[0] if argv else os.environ.get("TISCHLAB_GATEWAY_CONFIG", "/etc/tischlab/gateway.ini")
    logging.basicConfig(level=os.environ.get("TISCHLAB_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    agent = Agent(Config(path))
    try:
        asyncio.run(agent.run())
    except KeyboardInterrupt:
        pass
